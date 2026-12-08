"""Final research benchmark runner with per-run JSONL checkpointing, resume, and schedule verification.

Run from Major_project-research root with PYTHONPATH="$PWD/backend".
Freezes algorithm implementations at commit c23c56ceffe29cd9cefddd48f63fef7ebb283524.
"""
import argparse
import copy
import csv
import json
import os
import platform
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

import numpy as np
import torch

from app.algorithms.reinforcement_learning import DQNScheduler, QLearningScheduler
from app.config import COST_RATES, DEFAULT_CLUSTER_CONFIG
from app.evaluation.metrics import PerformanceEvaluator
from app.scheduler.decision_engine import SchedulingDecisionEngine
from app.simulation.resource_manager import ClusterResourceState
from app.workload.job_model import Job
from app.workload.workload_generator import WorkloadGenerator

# Frozen 12 implementations
DETERMINISTIC_ALGOS = ["FCFS", "SJF", "Priority", "EDF", "Greedy"]
METAHEURISTIC_ALGOS = ["GA", "PSO", "SA"]
RL_CORE_ALGOS = ["Q-Learning", "DQN"]
RL_ENHANCED_ALGOS = ["Q-Learning-Enhanced", "DQN-Enhanced"]
ALL_12_ALGOS = DETERMINISTIC_ALGOS + METAHEURISTIC_ALGOS + RL_CORE_ALGOS + RL_ENHANCED_ALGOS

# Preserved hyperparameters (non-RL unchanged; enhanced RL budgets selected via pilot_v2 validation)
ALGO_PARAMS: Dict[str, Dict[str, Any]] = {
    "GA": {"pop_size": 25, "generations": 25},
    "PSO": {"num_particles": 20, "iterations": 25},
    "SA": {"initial_temp": 500.0, "max_iter": 75},
    "Q-Learning": {"episodes": 30},
    "DQN": {"episodes": 25},
    "Q-Learning-Enhanced": {"episodes": 50},
    "DQN-Enhanced": {"episodes": 100},
}

WORKLOAD_MATRIX: Dict[str, List[int]] = {
    "LIGHT": [25, 50, 100, 250],
    "MEDIUM": [25, 50, 100, 250],
    "HEAVY": [25, 50, 100, 250],
    "BURSTY": [100, 250],
    "OVERLOADED": [100, 250],
}

FINAL_TEST_SEEDS = list(range(1001, 1011))  # 1001..1010 (10 independent seeds)
STOCHASTIC_ALGO_SEEDS = [10, 20, 30, 40, 50]
DETERMINISTIC_ALGO_SEEDS = [10]

PARADIGM_META: Dict[str, Tuple[str, bool, str]] = {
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

EFFICIENCY_FORMULA_DOC = {
    "overall_utilization": "round(0.45 * cpu_utilization + 0.45 * memory_utilization + 0.10 * gpu_utilization, 2)",
    "sla_violation_rate": "round((sla_violations_completed / max(1, completed_count)) * 100.0, 2)",
    "sla_failure_rate_including_unresolved": "round(((sla_violations_completed + unresolved_count) / total_jobs) * 100.0, 2)",
    "sla_failure_rate_including_unresolved_and_rejected": "round(((sla_violations_completed + unresolved_count + rejected_count) / total_jobs) * 100.0, 2)",
    "total_cost": "round(cpu_core_sec * 0.00005 + mem_gb_sec * 0.00001 + gpu_unit_sec * 0.0002 + sla_violations_completed * 25.0, 2)",
    "efficiency_score": "round(max(0.0, min(100.0, 0.4 * overall_utilization + 0.4 * (100.0 - sla_violation_rate) + 0.2 * max(0.0, 100.0 - avg_waiting_time))), 2)",
    "cost_rates": COST_RATES,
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
    """Independently verify job accounting, precedence, timing, SLA, and cluster capacity."""
    violations: List[str] = []
    total_jobs = len(jobs)
    completed_count = len(schedule)
    unresolved_count = max(0, total_jobs - completed_count - rejected_count)

    sched_ids = [j["job_id"] for j in schedule]
    if len(sched_ids) != len(set(sched_ids)):
        violations.append("Duplicate job_ids in schedule")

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
            violations.append(f"{j['job_id']}: finish-start {ft - st} != runtime {rt}")
        if abs(wt - round(st - arr, 2)) > 0.02:
            violations.append(f"{j['job_id']}: waiting_time {wt} != start-arrival {round(st - arr, 2)}")
        expected_sla = "VIOLATED" if ft > dl else "MET"
        if j.get("sla_status") != expected_sla:
            violations.append(f"{j['job_id']}: sla_status {j.get('sla_status')} != {expected_sla}")

    # Sweep-line exact resource usage check (O(K log K) instead of O(K^2))
    total_cpu = int(cluster["cpu_cores"])
    total_mem = float(cluster["memory_gb"]) * 1024.0
    total_gpu = int(cluster["gpu_units"])
    events: List[Tuple[float, int, int, float, int]] = []
    for j in schedule:
        st = float(j["start_time"])
        ft = float(j["finish_time"])
        c = int(j["cpu_cores"])
        m = float(j["memory_mb"])
        g = int(j["gpu_units"])
        # Release (-1) processed before allocate (+1) at equal timestamps
        events.append((st, 1, c, m, g))
        events.append((ft, -1, -c, -m, -g))
    events.sort(key=lambda e: (e[0], e[1]))

    cur_cpu, cur_mem, cur_gpu = 0, 0.0, 0
    max_cpu, max_mem, max_gpu = 0, 0.0, 0
    for t, _, dc, dm, dg in events:
        cur_cpu += dc
        cur_mem += dm
        cur_gpu += dg
        max_cpu = max(max_cpu, cur_cpu)
        max_mem = max(max_mem, cur_mem)
        max_gpu = max(max_gpu, cur_gpu)
        if cur_cpu > total_cpu:
            violations.append(f"t={t}: CPU {cur_cpu} > {total_cpu}")
        if cur_mem > total_mem + 1e-3:
            violations.append(f"t={t}: RAM {cur_mem} > {total_mem}")
        if cur_gpu > total_gpu:
            violations.append(f"t={t}: GPU {cur_gpu} > {total_gpu}")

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
    workload_key: str,
    scenario: str,
    n_jobs: int,
    workload_seed: int,
    algo: str,
    seed: int,
    run_status: str,
    jobs: List[Job],
    schedule: List[Dict[str, Any]],
    rejected_ids: set,
) -> List[Dict[str, Any]]:
    by_id = {s["job_id"]: s for s in schedule}
    rows: List[Dict[str, Any]] = []
    for j in jobs:
        if j.job_id in by_id:
            s = by_id[j.job_id]
            rows.append({
                "workload": workload_key,
                "scenario": scenario,
                "jobs": n_jobs,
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
            rows.append({
                "workload": workload_key,
                "scenario": scenario,
                "jobs": n_jobs,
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
                "sla_violated": j_status == "UNRESOLVED",
                "job_status": j_status,
                "cpu_cores": j.cpu_cores,
                "memory_mb": j.memory_mb,
                "gpu_units": j.gpu_units,
                "resource_id": None,
            })
    return rows


def run_single_experiment(
    workload_key: str,
    scenario: str,
    n: int,
    workload_seed: int,
    algo: str,
    seed: int,
    jobs: List[Job],
    train_workloads: List[List[Job]],
    train_seeds: List[int],
    cluster: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[Any], List[Dict[str, Any]], Dict[str, Any]]:
    seed_all(seed)
    start = time.perf_counter()
    timing_cat, uses_future, paradigm = PARADIGM_META[algo]
    is_rl = algo in RL_CORE_ALGOS or algo in RL_ENHANCED_ALGOS
    is_enhanced = algo in RL_ENHANCED_ALGOS
    state_mode = "enhanced" if is_enhanced else "aggregate"
    params = dict(ALGO_PARAMS.get(algo, {}))

    row: Dict[str, Any] = {
        "workload": workload_key,
        "scenario": scenario,
        "jobs": n,
        "workload_seed": workload_seed,
        "algorithm": algo,
        "seed": seed,
        "state_mode": state_mode if is_rl else "n/a",
        "action_masking": True if is_rl else False,
        "train_workload_seeds": ",".join(str(s) for s in train_seeds) if is_rl else "",
        "train_workload_count": len(train_workloads) if is_rl else 0,
        "episodes_budget": params.get("episodes", 0) if is_rl else 0,
        "timing_category": timing_cat,
        "uses_future_workload_info": uses_future,
        "scheduling_paradigm": paradigm,
    }
    history: List[Any] = []
    schedule: List[Dict[str, Any]] = []
    rejected_ids: set = set()
    rejected = 0

    try:
        if is_rl:
            is_ql = algo.startswith("Q-Learning")
            cls = QLearningScheduler if is_ql else DQNScheduler
            state = ClusterResourceState(
                total_cpu=cluster["cpu_cores"],
                total_memory_mb=cluster["memory_gb"] * 1024.0,
                total_gpu=cluster["gpu_units"],
            )
            agent = cls(**params, state_mode=state_mode, use_action_masking=True)
            train_input = copy.deepcopy(train_workloads[0]) if len(train_workloads) == 1 else copy.deepcopy(train_workloads)
            step_limit = max(500, 20 * n)

            t_train_start = time.perf_counter()
            trained = agent.train(train_input, state, max_steps=step_limit)
            train_seconds = time.perf_counter() - t_train_start

            t_eval_start = time.perf_counter()
            completed, reward = agent.evaluate_policy(copy.deepcopy(jobs), state, max_steps=step_limit)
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
                algo, copy.deepcopy(jobs), cluster, params or None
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
        sla_fail_all = metrics["sla_violation_count"] + unresolved + rejected
        row["sla_failure_count_including_unresolved_and_rejected"] = sla_fail_all
        row["sla_failure_rate_including_unresolved_and_rejected"] = round((sla_fail_all / n) * 100.0, 2) if n > 0 else 0.0
    except Exception as exc:
        row.update(
            status="error",
            error=repr(exc),
            completed=0,
            rejected=0,
            unresolved=n,
            sla_failure_count_including_unresolved=n,
            sla_failure_rate_including_unresolved=100.0,
            sla_failure_count_including_unresolved_and_rejected=n,
            sla_failure_rate_including_unresolved_and_rejected=100.0,
        )

    row["wall_seconds"] = round(time.perf_counter() - start, 6)
    verification = verify_schedule_constraints(schedule, jobs, cluster, rejected)
    row["schedule_verified"] = verification["valid"]
    job_rows = extract_job_schedule_rows(
        workload_key, scenario, n, workload_seed, algo, seed, row["status"], jobs, schedule, rejected_ids
    )
    return row, history, job_rows, verification


def append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\n")


def append_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: Optional[List[str]] = None) -> None:
    if not rows:
        return
    exists = path.exists() and path.stat().st_size > 0
    fields = fieldnames or list(rows[0].keys())
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            writer.writeheader()
        writer.writerows(rows)


def load_completed_keys(runs_jsonl: Path) -> set:
    done = set()
    if not runs_jsonl.exists():
        return done
    with runs_jsonl.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            done.add((rec["workload"], rec["algorithm"], int(rec["seed"])))
    return done


def finalize_outputs(out: Path, cluster: Dict[str, Any]) -> None:
    """Consolidate JSONL checkpoints into runs.csv, runs.json, summary.csv, and verification report."""
    import pandas as pd

    ckpt_dir = out / "checkpoints"
    runs_jsonl = ckpt_dir / "runs.jsonl"
    ver_jsonl = ckpt_dir / "verifications.jsonl"
    if not runs_jsonl.exists():
        print("No checkpointed runs found at", runs_jsonl)
        return

    rows = [json.loads(line) for line in runs_jsonl.open("r", encoding="utf-8") if line.strip()]
    # Deduplicate keeping latest on resume if any overlap occurred
    dedup: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
    for r in rows:
        dedup[(r["workload"], r["algorithm"], int(r["seed"]))] = r
    rows = list(dedup.values())

    df = pd.DataFrame(rows)
    scen_order = {"LIGHT": 0, "MEDIUM": 1, "HEAVY": 2, "BURSTY": 3, "OVERLOADED": 4}
    algo_order = {a: i for i, a in enumerate(ALL_12_ALGOS)}
    df["_s"] = df["scenario"].map(scen_order)
    df["_a"] = df["algorithm"].map(algo_order)
    df = df.sort_values(["_s", "jobs", "workload_seed", "_a", "seed"]).drop(columns=["_s", "_a"])

    df.to_csv(out / "runs.csv", index=False)
    (out / "runs.json").write_text(df.to_json(orient="records", indent=2), encoding="utf-8")

    metric_cols = [
        "makespan", "avg_waiting_time", "max_waiting_time",
        "cpu_utilization", "memory_utilization", "gpu_utilization", "overall_utilization",
        "sla_violation_count", "sla_violation_rate",
        "sla_failure_count_including_unresolved", "sla_failure_rate_including_unresolved",
        "sla_failure_count_including_unresolved_and_rejected", "sla_failure_rate_including_unresolved_and_rejected",
        "completion_rate", "total_cost", "efficiency_score",
        "wall_seconds", "offline_opt_seconds", "train_seconds", "eval_seconds",
        "evaluation_reward", "completed", "rejected", "unresolved",
    ]
    summary_rows = []
    for (scenario, n_jobs, algo, status), grp in df.groupby(["scenario", "jobs", "algorithm", "status"], dropna=False):
        srow: Dict[str, Any] = {
            "scenario": scenario,
            "jobs": int(n_jobs),
            "algorithm": algo,
            "status": status,
            "run_count": len(grp),
            "distinct_workloads": int(grp["workload_seed"].nunique()),
            "uses_future_workload_info": bool(grp["uses_future_workload_info"].iloc[0]),
            "timing_category": str(grp["timing_category"].iloc[0]),
        }
        for col in metric_cols:
            if col in grp.columns:
                vals = grp[col].dropna()
                srow[f"{col}_mean"] = round(float(vals.mean()), 4) if len(vals) > 0 else None
                srow[f"{col}_std"] = round(float(vals.std(ddof=1)) if len(vals) > 1 else 0.0, 4) if len(vals) > 0 else None
        summary_rows.append(srow)

    sdf = pd.DataFrame(summary_rows)
    sdf["_s"] = sdf["scenario"].map(scen_order)
    sdf["_a"] = sdf["algorithm"].map(algo_order)
    sdf = sdf.sort_values(["_s", "jobs", "_a", "status"]).drop(columns=["_s", "_a"])
    sdf.to_csv(out / "summary.csv", index=False)

    if ver_jsonl.exists():
        vers = [json.loads(line) for line in ver_jsonl.open("r", encoding="utf-8") if line.strip()]
        ver_dedup = {(v["workload"], v["algorithm"], int(v["seed"])): v for v in vers}
        all_v = list(ver_dedup.values())
        invalid = [v for v in all_v if not v["valid"]]
        (out / "schedule_verification.json").write_text(
            json.dumps({"total_runs_verified": len(all_v), "all_valid": len(invalid) == 0, "invalid_runs": invalid[:50]}, indent=2),
            encoding="utf-8",
        )


def write_config(out: Path, cluster: Dict[str, Any], args: argparse.Namespace) -> None:
    git_sha = "unknown"
    try:
        git_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        pass
    cfg = {
        "git_commit": git_sha,
        "cluster": cluster,
        "algorithms": ALL_12_ALGOS,
        "algo_params": ALGO_PARAMS,
        "workload_matrix": WORKLOAD_MATRIX,
        "test_workload_seeds": FINAL_TEST_SEEDS,
        "train_seed_scheme": {
            "single_workload": "10000 + workload_seed (11001..11010)",
            "multi_workload_enhanced": "[10000 + workload_seed + 100*k for k in 0..4] (11001..11410)",
            "validation_disjoint": [20001, 20002, 20003],
        },
        "deterministic_algo_seeds": DETERMINISTIC_ALGO_SEEDS,
        "stochastic_algo_seeds": STOCHASTIC_ALGO_SEEDS,
        "efficiency_and_cost_definitions": EFFICIENCY_FORMULA_DOC,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "numpy": np.__version__,
        "torch": torch.__version__,
        "torch_num_threads": torch.get_num_threads(),
        "cli_args": vars(args),
    }
    (out / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def main() -> None:
    torch.set_num_threads(1)
    parser = argparse.ArgumentParser(description="Final 6,400-run research benchmark runner with checkpoint/resume.")
    parser.add_argument("--out", default="research_results/final")
    parser.add_argument("--scenarios", nargs="+", default=list(WORKLOAD_MATRIX.keys()), choices=list(WORKLOAD_MATRIX.keys()))
    parser.add_argument("--sizes", nargs="+", type=int, default=None)
    parser.add_argument("--seeds", nargs="+", type=int, default=FINAL_TEST_SEEDS)
    parser.add_argument("--algo-seeds", nargs="+", type=int, default=STOCHASTIC_ALGO_SEEDS)
    parser.add_argument("--max-jobs", type=int, default=None, help="Safe boundary cap: skip tasks with jobs > max_jobs.")
    parser.add_argument("--algorithms", nargs="+", default=ALL_12_ALGOS, choices=ALL_12_ALGOS)
    parser.add_argument("--tasks-file", default=None, help="Optional JSON list of {scenario, jobs, seed} tasks.")
    parser.add_argument("--no-resume", action="store_true", help="Do not skip already-checkpointed runs.")
    parser.add_argument("--smoke-test", action="store_true", help="Run 1 seed (9001) across sizes 50, 100, 250 on MEDIUM.")
    parser.add_argument("--finalize-only", action="store_true", help="Only consolidate existing checkpoints.")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ckpt_dir = out / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    wl_dir = out / "workloads"
    wl_dir.mkdir(parents=True, exist_ok=True)
    sched_dir = out / "job_schedules"
    sched_dir.mkdir(parents=True, exist_ok=True)

    cluster = dict(DEFAULT_CLUSTER_CONFIG)
    write_config(out, cluster, args)

    if args.finalize_only:
        finalize_outputs(out, cluster)
        return

    runs_jsonl = ckpt_dir / "runs.jsonl"
    hist_jsonl = ckpt_dir / "histories.jsonl"
    ver_jsonl = ckpt_dir / "verifications.jsonl"
    completed_keys = set() if args.no_resume else load_completed_keys(runs_jsonl)

    if args.smoke_test:
        plan = [("MEDIUM", [50, 100, 250], [9001], [10], None)]
    elif args.tasks_file:
        task_items = json.loads(Path(args.tasks_file).read_text(encoding="utf-8"))
        plan = [
            (
                t["scenario"],
                [int(t["jobs"])],
                [int(t["seed"])],
                None,
                {(str(a), int(s)) for a, s in t["only_runs"]} if "only_runs" in t else None,
            )
            for t in task_items
        ]
    else:
        plan = [
            (
                scen,
                [s for s in WORKLOAD_MATRIX[scen] if (args.sizes is None or s in args.sizes)],
                args.seeds,
                None,
                None,
            )
            for scen in args.scenarios
        ]

    for scenario, sizes, w_seeds, forced_algo_seeds, allowed_runs in plan:
        for n in sizes:
            if args.max_jobs is not None and n > args.max_jobs:
                print(f"[BOUNDARY] Skipping {scenario}-{n} (> --max-jobs {args.max_jobs})", flush=True)
                continue
            sched_csv = sched_dir / f"{scenario}_{n}.csv"
            for w_seed in w_seeds:
                key = f"{scenario}-{n}-{w_seed}"
                jobs = WorkloadGenerator.generate_scenario(scenario, n, w_seed)
                single_train_seed = 10000 + w_seed
                multi_train_seeds = [10000 + w_seed + 100 * k for k in range(5)]
                train_single = [WorkloadGenerator.generate_scenario(scenario, n, single_train_seed)]
                train_multi = [WorkloadGenerator.generate_scenario(scenario, n, s) for s in multi_train_seeds]

                wl_path = wl_dir / f"{key}.json"
                if not wl_path.exists():
                    wl_path.write_text(
                        json.dumps({
                            "workload": key,
                            "scenario": scenario,
                            "jobs": n,
                            "test_seed": w_seed,
                            "single_train_seed": single_train_seed,
                            "multi_train_seeds": multi_train_seeds,
                            "test": [j.model_dump() for j in jobs],
                        }, indent=2),
                        encoding="utf-8",
                    )

                for algo in args.algorithms:
                    if forced_algo_seeds is not None:
                        a_seeds = forced_algo_seeds
                    elif algo in DETERMINISTIC_ALGOS:
                        a_seeds = DETERMINISTIC_ALGO_SEEDS
                    else:
                        a_seeds = list(args.algo_seeds)

                    is_enhanced = algo in RL_ENHANCED_ALGOS
                    tr_ws = train_multi if is_enhanced else train_single
                    tr_seeds = multi_train_seeds if is_enhanced else [single_train_seed]

                    for a_seed in a_seeds:
                        if allowed_runs is not None and (algo, int(a_seed)) not in allowed_runs:
                            continue
                        if (key, algo, a_seed) in completed_keys:
                            continue

                        row, hist, j_rows, ver = run_single_experiment(
                            workload_key=key,
                            scenario=scenario,
                            n=n,
                            workload_seed=w_seed,
                            algo=algo,
                            seed=a_seed,
                            jobs=jobs,
                            train_workloads=tr_ws,
                            train_seeds=tr_seeds,
                            cluster=cluster,
                        )
                        append_jsonl(runs_jsonl, row)
                        append_jsonl(hist_jsonl, {"workload": key, "algorithm": algo, "seed": a_seed, "history": hist})
                        append_jsonl(ver_jsonl, {"workload": key, "algorithm": algo, "seed": a_seed, **ver})
                        append_csv(sched_csv, j_rows)
                        completed_keys.add((key, algo, a_seed))
                        print(
                            f"{key} {algo:20s} seed={a_seed:2d} status={row['status']} "
                            f"comp={row['completed']}/{n} wall={row['wall_seconds']:.3f}s verified={ver['valid']}",
                            flush=True,
                        )

    finalize_outputs(out, cluster)


if __name__ == "__main__":
    main()
