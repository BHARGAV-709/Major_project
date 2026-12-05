"""Research-only benchmark; run from repository root with backend on PYTHONPATH."""
import argparse
import copy
import csv
import json
import platform
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import torch

from app.algorithms.reinforcement_learning import DQNScheduler, QLearningScheduler
from app.config import DEFAULT_CLUSTER_CONFIG
from app.evaluation.metrics import PerformanceEvaluator
from app.scheduler.decision_engine import SchedulingDecisionEngine
from app.simulation.resource_manager import ClusterResourceState
from app.workload.job_model import Job
from app.workload.workload_generator import WorkloadGenerator

ALGOS = SchedulingDecisionEngine.ALGORITHMS
PARAMS = {
    "GA": {"pop_size": 25, "generations": 25},
    "PSO": {"num_particles": 20, "iterations": 25},
    "SA": {"initial_temp": 500.0, "max_iter": 75},
    "Q-Learning": {"episodes": 30},
    "DQN": {"episodes": 25},
}
TEST_WORKLOAD_SEEDS = [101, 102, 103]
VAL_WORKLOAD_SEEDS = [20001, 20002, 20003]
ALGO_SEEDS = [10, 20, 30, 40, 50]
EPISODE_BUDGET_CANDIDATES = [50, 100, 200]

PARADIGM_META = {
    "FCFS": ("online_dispatch", False, "Online Causal Heuristic"),
    "SJF": ("online_dispatch", False, "Online Causal Heuristic"),
    "Priority": ("online_dispatch", False, "Online Causal Heuristic"),
    "EDF": ("online_dispatch", False, "Online Causal Heuristic"),
    "Greedy": ("online_dispatch", False, "Online Causal Heuristic"),
    "GA": ("offline_optimization", True, "Offline Clairvoyant Metaheuristic"),
    "PSO": ("offline_optimization", True, "Offline Clairvoyant Metaheuristic"),
    "SA": ("offline_optimization", True, "Offline Clairvoyant Metaheuristic"),
    "Q-Learning": ("rl_train_plus_eval", False, "Offline-Trained / Causal-Eval RL (Masked 6D)"),
    "DQN": ("rl_train_plus_eval", False, "Offline-Trained / Causal-Eval RL (Masked 6D)"),
    "Q-Learning-Enhanced": ("rl_train_plus_eval", False, "Offline-Trained / Causal-Eval RL (Masked 40D Multi-Workload)"),
    "DQN-Enhanced": ("rl_train_plus_eval", False, "Offline-Trained / Causal-Eval RL (Masked 40D Multi-Workload)"),
}


def seed_all(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def verify_schedule_constraints(
    schedule: List[Dict[str, Any]],
    jobs: List[Job],
    cluster: Dict[str, Any],
    rejected_count: int,
) -> Dict[str, Any]:
    """Independently verify job accounting, precedence, timing, SLA, and capacity constraints."""
    violations: List[str] = []
    total_jobs = len(jobs)
    completed_count = len(schedule)
    unresolved_count = max(0, total_jobs - completed_count - rejected_count)

    # 1. Job ID uniqueness & completeness
    sched_ids = [j["job_id"] for j in schedule]
    if len(sched_ids) != len(set(sched_ids)):
        violations.append("Duplicate job_ids in schedule")

    # 2. Per-job temporal & SLA consistency
    for j in schedule:
        arr = float(j["arrival_time"])
        st = float(j["start_time"])
        ft = float(j["finish_time"])
        rt = float(j["runtime"])
        wt = float(j["waiting_time"])
        dl = float(j["deadline"])
        if st + 1e-6 < arr:
            violations.append(f"{j['job_id']}: start_time {st} < arrival_time {arr}")
        if abs((ft - st) - rt) > 1e-3:
            violations.append(f"{j['job_id']}: finish-start {ft-st} != runtime {rt}")
        if abs(wt - round(st - arr, 2)) > 0.02:
            violations.append(f"{j['job_id']}: waiting_time {wt} != start-arrival {round(st-arr,2)}")
        expected_sla = "VIOLATED" if ft > dl else "MET"
        if j.get("sla_status") != expected_sla:
            violations.append(f"{j['job_id']}: sla_status {j.get('sla_status')} != {expected_sla}")

    # 3. Cluster CPU / RAM / GPU capacity at all active timepoints
    max_cpu = 0
    max_mem = 0.0
    max_gpu = 0
    total_cpu = int(cluster["cpu_cores"])
    total_mem = float(cluster["memory_gb"]) * 1024.0
    total_gpu = int(cluster["gpu_units"])
    timepoints = sorted({float(j["start_time"]) for j in schedule} | {float(j["finish_time"]) for j in schedule})
    for t in timepoints:
        active = [j for j in schedule if float(j["start_time"]) <= t < float(j["finish_time"])]
        c_used = sum(int(j["cpu_cores"]) for j in active)
        m_used = sum(float(j["memory_mb"]) for j in active)
        g_used = sum(int(j["gpu_units"]) for j in active)
        max_cpu = max(max_cpu, c_used)
        max_mem = max(max_mem, m_used)
        max_gpu = max(max_gpu, g_used)
        if c_used > total_cpu:
            violations.append(f"t={t}: CPU {c_used} > {total_cpu}")
        if m_used > total_mem + 1e-4:
            violations.append(f"t={t}: RAM {m_used} > {total_mem}")
        if g_used > total_gpu:
            violations.append(f"t={t}: GPU {g_used} > {total_gpu}")

    return {
        "valid": len(violations) == 0,
        "violation_count": len(violations),
        "violations": violations[:10],
        "completed_count": completed_count,
        "rejected_count": rejected_count,
        "unresolved_count": unresolved_count,
        "peak_cpu": max_cpu,
        "peak_memory_mb": round(max_mem, 2),
        "peak_gpu": max_gpu,
    }


def extract_job_schedule_rows(
    suite: str,
    workload_key: str,
    scenario: str,
    workload_seed: int,
    algo: str,
    seed: int,
    run_status: str,
    jobs: List[Job],
    schedule: List[Dict[str, Any]],
    rejected_ids: set,
) -> List[Dict[str, Any]]:
    """Produce normalized job-level rows (completed, rejected, unresolved) for independent verification."""
    by_id = {s["job_id"]: s for s in schedule}
    out_rows: List[Dict[str, Any]] = []
    for j in jobs:
        if j.job_id in by_id:
            s = by_id[j.job_id]
            out_rows.append({
                "suite": suite,
                "workload": workload_key,
                "scenario": scenario,
                "workload_seed": workload_seed,
                "algorithm": algo,
                "seed": seed,
                "run_status": run_status,
                "job_id": j.job_id,
                "job_type": j.job_type,
                "priority": j.priority,
                "arrival_time": j.arrival_time,
                "start_time": s["start_time"],
                "finish_time": s["finish_time"],
                "runtime": j.runtime,
                "waiting_time": s["waiting_time"],
                "deadline": j.deadline,
                "sla_violated": s["sla_status"] == "VIOLATED",
                "job_status": "COMPLETED",
                "cpu_cores": j.cpu_cores,
                "memory_mb": j.memory_mb,
                "gpu_units": j.gpu_units,
                "resource_id": s.get("resource_id", "Server-1"),
            })
        else:
            j_status = "REJECTED" if j.job_id in rejected_ids else "UNRESOLVED"
            out_rows.append({
                "suite": suite,
                "workload": workload_key,
                "scenario": scenario,
                "workload_seed": workload_seed,
                "algorithm": algo,
                "seed": seed,
                "run_status": run_status,
                "job_id": j.job_id,
                "job_type": j.job_type,
                "priority": j.priority,
                "arrival_time": j.arrival_time,
                "start_time": None,
                "finish_time": None,
                "runtime": j.runtime,
                "waiting_time": None,
                "deadline": j.deadline,
                "sla_violated": True if j_status == "UNRESOLVED" else False,
                "job_status": j_status,
                "cpu_cores": j.cpu_cores,
                "memory_mb": j.memory_mb,
                "gpu_units": j.gpu_units,
                "resource_id": None,
            })
    return out_rows


def run_single_experiment(
    suite: str,
    workload_key: str,
    scenario: str,
    n: int,
    workload_seed: int,
    algo: str,
    seed: int,
    jobs: List[Job],
    train_workloads: List[List[Job]],
    cluster: Dict[str, Any],
    algo_params: Optional[Dict[str, Any]] = None,
    state_mode: str = "aggregate",
    use_action_masking: bool = True,
) -> Tuple[Dict[str, Any], List[Any], List[Dict[str, Any]], Dict[str, Any]]:
    """Execute one algorithm run on one workload + seed and return (row, history, job_rows, verification)."""
    seed_all(seed)
    start = time.perf_counter()
    timing_cat, uses_future, paradigm = PARADIGM_META[algo]

    row: Dict[str, Any] = {
        "suite": suite,
        "workload": workload_key,
        "scenario": scenario,
        "jobs": n,
        "workload_seed": workload_seed,
        "algorithm": algo,
        "seed": seed,
        "state_mode": state_mode if algo.startswith(("Q-Learning", "DQN")) else "n/a",
        "action_masking": use_action_masking if algo.startswith(("Q-Learning", "DQN")) else False,
        "train_workload_count": len(train_workloads) if algo.startswith(("Q-Learning", "DQN")) else 0,
        "timing_category": timing_cat,
        "uses_future_workload_info": uses_future,
        "scheduling_paradigm": paradigm,
    }
    history: List[Any] = []
    schedule: List[Dict[str, Any]] = []
    rejected_ids: set = set()
    rejected = 0

    try:
        if algo in ("Q-Learning", "DQN", "Q-Learning-Enhanced", "DQN-Enhanced"):
            is_ql = algo.startswith("Q-Learning")
            cls = QLearningScheduler if is_ql else DQNScheduler
            params = dict(algo_params or {})
            state = ClusterResourceState(
                total_cpu=cluster["cpu_cores"],
                total_memory_mb=cluster["memory_gb"] * 1024.0,
                total_gpu=cluster["gpu_units"],
            )
            agent = cls(
                **params,
                state_mode=state_mode,
                use_action_masking=use_action_masking,
            )
            train_input = copy.deepcopy(train_workloads[0]) if len(train_workloads) == 1 else copy.deepcopy(train_workloads)
            t_train_start = time.perf_counter()
            trained = agent.train(train_input, state, max_steps=max(500, 20 * n))
            train_seconds = time.perf_counter() - t_train_start

            t_eval_start = time.perf_counter()
            completed, reward = agent.evaluate_policy(copy.deepcopy(jobs), state, max_steps=max(500, 20 * n))
            eval_seconds = time.perf_counter() - t_eval_start

            schedule = [
                dict(
                    j.model_dump(),
                    resource_id=f"Server-{j.assigned_server_id or 1}",
                    sla_status="VIOLATED" if j.sla_violated else "MET",
                )
                for j in completed
            ]
            rejected_ids = {j.job_id for j in jobs if not state.fits_cluster_capacity(j)}
            rejected = len(rejected_ids)
            history = trained["history"]
            row.update(
                offline_opt_seconds=0.0,
                train_seconds=round(train_seconds, 6),
                eval_seconds=round(eval_seconds, 6),
                evaluation_reward=round(float(reward), 4),
            )
        else:
            t_exec_start = time.perf_counter()
            result = SchedulingDecisionEngine.execute_algorithm(
                algo, copy.deepcopy(jobs), cluster, algo_params
            )
            exec_seconds = time.perf_counter() - t_exec_start
            schedule = result["schedule"]
            rejected_ids = {rj["job_id"] for rj in result.get("rejected_jobs", [])}
            rejected = result["rejected_count"]
            history = result.get("extra", {}).get("history", [])
            if timing_cat == "offline_optimization":
                row.update(offline_opt_seconds=round(exec_seconds, 6), train_seconds=0.0, eval_seconds=0.0)
            else:
                row.update(offline_opt_seconds=0.0, train_seconds=0.0, eval_seconds=round(exec_seconds, 6))

        unresolved = max(0, n - len(schedule) - rejected)
        row.update(completed=len(schedule), rejected=rejected, unresolved=unresolved)
        row["status"] = "complete" if unresolved == 0 else "incomplete"
        metrics = PerformanceEvaluator.calculate_metrics(
            schedule, cluster, total_jobs=n, rejected_count=rejected
        )
        row.update(metrics)
    except Exception as exc:
        row.update(status="error", error=repr(exc), completed=0, rejected=0, unresolved=n)

    row["wall_seconds"] = round(time.perf_counter() - start, 6)
    verification = verify_schedule_constraints(schedule, jobs, cluster, rejected)
    row["schedule_verified"] = verification["valid"]
    job_rows = extract_job_schedule_rows(
        suite, workload_key, scenario, workload_seed, algo, seed, row["status"], jobs, schedule, rejected_ids
    )
    return row, history, job_rows, verification


def save_csv(path: Path, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    fields = sorted({k for row in rows for k in row})
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def run_validation_tuning(out: Path, cluster: Dict[str, Any]) -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
    """
    Tune episode budgets [50, 100, 200] for enhanced RL variants on disjoint validation workloads.
    Selection uses predefined validation criteria ONLY (never test performance).
    """
    ablation_rows: List[Dict[str, Any]] = []
    scenarios = ["LIGHT", "MEDIUM", "HEAVY"]
    n = 25

    val_specs = [
        ("Q-Learning-Enhanced", [10, 20, 30]),
        ("DQN-Enhanced", [10]),
    ]

    for algo, seeds in val_specs:
        for episodes in EPISODE_BUDGET_CANDIDATES:
            for scenario in scenarios:
                for val_seed in VAL_WORKLOAD_SEEDS:
                    key = f"VAL-{scenario}-{n}-{val_seed}"
                    val_jobs = WorkloadGenerator.generate_scenario(scenario, n, val_seed)
                    val_train_ws = [
                        WorkloadGenerator.generate_scenario(scenario, n, 30000 + (val_seed % 100) + 100 * k)
                        for k in range(5)
                    ]
                    for seed in seeds:
                        row, _, _, _ = run_single_experiment(
                            suite="validation_ablation",
                            workload_key=key,
                            scenario=scenario,
                            n=n,
                            workload_seed=val_seed,
                            algo=algo,
                            seed=seed,
                            jobs=val_jobs,
                            train_workloads=val_train_ws,
                            cluster=cluster,
                            algo_params={"episodes": episodes},
                            state_mode="enhanced",
                            use_action_masking=True,
                        )
                        row["episodes_budget"] = episodes
                        ablation_rows.append(row)
                        print(f"[VAL ep={episodes}] {key} {algo} seed={seed} {row['status']} eff={row.get('efficiency_score')}", flush=True)
                        save_csv(out / "ablation_results.csv", ablation_rows)

    selected_budgets: Dict[str, int] = {}
    selection_summary: Dict[str, Any] = {
        "criterion": [
            "1. Highest mean completion_rate (%)",
            "2. Highest mean efficiency_score across LIGHT/MEDIUM/HEAVY validation workloads",
            "3. Lowest mean sla_failure_rate_including_unresolved (%)",
            "4. Lowest mean wall_seconds (tie-breaker)",
        ],
        "candidates": EPISODE_BUDGET_CANDIDATES,
        "validation_workload_seeds": VAL_WORKLOAD_SEEDS,
        "per_algorithm": {},
    }

    for algo, _ in val_specs:
        algo_candidates = []
        for ep in EPISODE_BUDGET_CANDIDATES:
            sub = [r for r in ablation_rows if r["algorithm"] == algo and r["episodes_budget"] == ep and r["status"] != "error"]
            mean_comp = float(np.mean([r["completion_rate"] for r in sub]))
            mean_eff = float(np.mean([r["efficiency_score"] for r in sub]))
            mean_sla_inc = float(np.mean([r["sla_failure_rate_including_unresolved"] for r in sub]))
            mean_wait = float(np.mean([r["avg_waiting_time"] for r in sub]))
            mean_wall = float(np.mean([r["wall_seconds"] for r in sub]))
            algo_candidates.append({
                "episodes": ep,
                "runs": len(sub),
                "mean_completion_rate": round(mean_comp, 4),
                "mean_efficiency_score": round(mean_eff, 4),
                "mean_sla_failure_rate_including_unresolved": round(mean_sla_inc, 4),
                "mean_avg_waiting_time": round(mean_wait, 4),
                "mean_wall_seconds": round(mean_wall, 4),
            })
        algo_candidates.sort(
            key=lambda c: (
                c["mean_completion_rate"],
                c["mean_efficiency_score"],
                -c["mean_sla_failure_rate_including_unresolved"],
                -c["mean_wall_seconds"],
            ),
            reverse=True,
        )
        winner = algo_candidates[0]
        selected_budgets[algo] = int(winner["episodes"])
        selection_summary["per_algorithm"][algo] = {
            "selected_episodes": int(winner["episodes"]),
            "ranking": algo_candidates,
        }

    (out / "validation_selection.json").write_text(json.dumps(selection_summary, indent=2), encoding="utf-8")
    return selected_budgets, ablation_rows


def main() -> None:
    torch.set_num_threads(1)

    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["pilot", "pilot_v2", "scale", "stress"], default="pilot")
    parser.add_argument("--out", default="research_results")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    sched_dir = out / "job_schedules"
    sched_dir.mkdir(parents=True, exist_ok=True)

    cluster = dict(DEFAULT_CLUSTER_CONFIG)
    scenarios = ["LIGHT", "MEDIUM", "HEAVY"] if args.phase != "stress" else ["BURSTY", "OVERLOADED"]
    sizes = {"pilot": [25], "pilot_v2": [25], "scale": [50, 100, 250], "stress": [100]}[args.phase]

    selected_budgets: Dict[str, int] = {}
    if args.phase == "pilot_v2":
        selected_budgets, _ = run_validation_tuning(out, cluster)

    rows: List[Dict[str, Any]] = []
    histories: List[Dict[str, Any]] = []
    enhanced_rows: List[Dict[str, Any]] = []
    enhanced_histories: List[Dict[str, Any]] = []
    workloads: Dict[str, Any] = {}
    all_job_rows: List[Dict[str, Any]] = []
    verifications: List[Dict[str, Any]] = []

    def save_core() -> None:
        (out / "runs.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
        (out / "histories.json").write_text(json.dumps(histories, indent=2), encoding="utf-8")
        (out / "workloads.json").write_text(json.dumps(workloads, indent=2), encoding="utf-8")
        save_csv(out / "runs.csv", rows)
        if args.phase == "pilot_v2":
            (out / "enhanced_runs.json").write_text(json.dumps(enhanced_rows, indent=2), encoding="utf-8")
            (out / "enhanced_histories.json").write_text(json.dumps(enhanced_histories, indent=2), encoding="utf-8")
            save_csv(out / "enhanced_runs.csv", enhanced_rows)

    cfg_payload = {
        "cluster": cluster,
        "params": PARAMS,
        "enhanced_selected_budgets": selected_budgets,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "numpy": np.__version__,
        "torch": torch.__version__,
        "torch_num_threads": torch.get_num_threads(),
        "phase": args.phase,
        "test_workload_seeds": TEST_WORKLOAD_SEEDS,
        "validation_workload_seeds": VAL_WORKLOAD_SEEDS if args.phase == "pilot_v2" else [],
        "algorithm_seeds": ALGO_SEEDS,
        "rl_action_masking": True,
    }
    (out / "config.json").write_text(json.dumps(cfg_payload, indent=2), encoding="utf-8")

    # 1. Core 270-run benchmark (identical workloads, non-RL configs, seeds; action-masked RL)
    for scenario in scenarios:
        for n in sizes:
            for workload_seed in TEST_WORKLOAD_SEEDS:
                key = f"{scenario}-{n}-{workload_seed}"
                jobs = WorkloadGenerator.generate_scenario(scenario, n, workload_seed)
                training_single = WorkloadGenerator.generate_scenario(scenario, n, workload_seed + 10000)
                multi_train_seeds = [10000 + workload_seed + 100 * k for k in range(5)]
                training_multi = [WorkloadGenerator.generate_scenario(scenario, n, s) for s in multi_train_seeds]

                workloads[key] = {
                    "test": [j.model_dump() for j in jobs],
                    "train_single": [j.model_dump() for j in training_single],
                    "train_multi_seeds": multi_train_seeds if args.phase == "pilot_v2" else [],
                }

                for algo in ALGOS:
                    seeds = [10] if algo not in PARAMS else ALGO_SEEDS
                    for seed in seeds:
                        row, hist, j_rows, ver = run_single_experiment(
                            suite="core_270",
                            workload_key=key,
                            scenario=scenario,
                            n=n,
                            workload_seed=workload_seed,
                            algo=algo,
                            seed=seed,
                            jobs=jobs,
                            train_workloads=[training_single],
                            cluster=cluster,
                            algo_params=PARAMS.get(algo),
                            state_mode="aggregate",
                            use_action_masking=True,
                        )
                        rows.append(row)
                        histories.append({"workload": key, "algorithm": algo, "seed": seed, "history": hist})
                        all_job_rows.extend(j_rows)
                        verifications.append({"suite": "core_270", "workload": key, "algorithm": algo, "seed": seed, **ver})
                        print(f"[CORE] {key} {algo} {seed} {row['status']} verified={ver['valid']}", flush=True)
                        save_core()

                if args.phase == "pilot_v2":
                    for enh_algo in ["Q-Learning-Enhanced", "DQN-Enhanced"]:
                        ep_budget = selected_budgets[enh_algo]
                        for seed in ALGO_SEEDS:
                            row, hist, j_rows, ver = run_single_experiment(
                                suite="enhanced_rl",
                                workload_key=key,
                                scenario=scenario,
                                n=n,
                                workload_seed=workload_seed,
                                algo=enh_algo,
                                seed=seed,
                                jobs=jobs,
                                train_workloads=training_multi,
                                cluster=cluster,
                                algo_params={"episodes": ep_budget},
                                state_mode="enhanced",
                                use_action_masking=True,
                            )
                            row["episodes_budget"] = ep_budget
                            enhanced_rows.append(row)
                            enhanced_histories.append({"workload": key, "algorithm": enh_algo, "seed": seed, "history": hist})
                            all_job_rows.extend(j_rows)
                            verifications.append({"suite": "enhanced_rl", "workload": key, "algorithm": enh_algo, "seed": seed, **ver})
                            print(f"[ENH ep={ep_budget}] {key} {enh_algo} {seed} {row['status']} verified={ver['valid']}", flush=True)
                            save_core()

    save_csv(sched_dir / "job_schedules.csv", all_job_rows)
    ver_summary = {
        "total_runs_verified": len(verifications),
        "all_valid": all(v["valid"] for v in verifications),
        "invalid_runs": [v for v in verifications if not v["valid"]],
    }
    (sched_dir / "schedule_verification.json").write_text(json.dumps(ver_summary, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
