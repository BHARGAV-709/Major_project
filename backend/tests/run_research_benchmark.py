"""Research-only benchmark; run from repository root with backend on PYTHONPATH."""
import argparse
import copy
import csv
import json
import platform
import random
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np
import torch
from app.config import DEFAULT_CLUSTER_CONFIG
from app.workload.workload_generator import WorkloadGenerator
from app.scheduler.decision_engine import SchedulingDecisionEngine
from app.simulation.resource_manager import ClusterResourceState
from app.algorithms.reinforcement_learning import QLearningScheduler, DQNScheduler
from app.evaluation.metrics import PerformanceEvaluator

ALGOS = SchedulingDecisionEngine.ALGORITHMS
PARAMS = {"GA": {"pop_size": 25, "generations": 25},
          "PSO": {"num_particles": 20, "iterations": 25},
          "SA": {"initial_temp": 500.0, "max_iter": 75},
          "Q-Learning": {"episodes": 30}, "DQN": {"episodes": 25}}

def seed_all(seed):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["pilot", "scale", "stress"], default="pilot")
    parser.add_argument("--out", default="research_results")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    cluster = dict(DEFAULT_CLUSTER_CONFIG)
    scenarios = ["LIGHT", "MEDIUM", "HEAVY"] if args.phase != "stress" else ["BURSTY", "OVERLOADED"]
    sizes = {"pilot": [25], "scale": [50, 100, 250], "stress": [100]}[args.phase]
    rows = []
    histories = []
    workloads = {}
    def save():
        (out / "runs.json").write_text(json.dumps(rows, indent=2))
        (out / "histories.json").write_text(json.dumps(histories, indent=2))
        (out / "workloads.json").write_text(json.dumps(workloads, indent=2))
        if rows:
            fields = sorted({k for row in rows for k in row})
            with (out / "runs.csv").open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
    (out / "config.json").write_text(json.dumps({"cluster": cluster, "params": PARAMS,
        "python": platform.python_version(), "platform": platform.platform(),
        "numpy": np.__version__, "torch": torch.__version__, "phase": args.phase,
        "test_workload_seeds": [101, 102, 103], "algorithm_seeds": [10,20,30,40,50]}, indent=2))
    for scenario in scenarios:
        for n in sizes:
            for workload_seed in [101, 102, 103]:
                key = f"{scenario}-{n}-{workload_seed}"
                jobs = WorkloadGenerator.generate_scenario(scenario, n, workload_seed)
                training = WorkloadGenerator.generate_scenario(scenario, n, workload_seed + 10000)
                workloads[key] = {"test": [asdict(j) for j in jobs],
                                  "train": [asdict(j) for j in training]}
                for algo in ALGOS:
                    for seed in ([10] if algo not in PARAMS else [10,20,30,40,50]):
                        seed_all(seed)
                        start = time.perf_counter()
                        row = {"workload": key, "scenario": scenario, "jobs": n,
                               "workload_seed": workload_seed, "algorithm": algo, "seed": seed}
                        try:
                            if algo in ("Q-Learning", "DQN"):
                                state = ClusterResourceState(total_cpu=cluster["cpu_cores"],
                                    total_memory_mb=cluster["memory_gb"]*1024, total_gpu=cluster["gpu_units"])
                                agent = (QLearningScheduler if algo == "Q-Learning" else DQNScheduler)(**PARAMS[algo])
                                trained = agent.train(copy.deepcopy(training), state)
                                train_seconds = time.perf_counter() - start
                                completed, reward = agent.evaluate_policy(copy.deepcopy(jobs), state, max_steps=max(500, 20*n))
                                schedule = [dict(asdict(j), sla_status="VIOLATED" if j.sla_violated else "MET") for j in completed]
                                rejected = sum(not state.fits_cluster_capacity(j) for j in jobs)
                                history = trained["history"]
                                row.update(train_seconds=train_seconds, evaluation_reward=reward)
                            else:
                                result = SchedulingDecisionEngine.execute_algorithm(algo, copy.deepcopy(jobs), cluster, PARAMS.get(algo))
                                schedule = result["schedule"]
                                rejected = result["rejected_count"]
                                history = result.get("extra", {}).get("history", [])
                            row.update(completed=len(schedule), rejected=rejected,
                                       unresolved=n-len(schedule)-rejected)
                            row["status"] = "complete" if row["unresolved"] == 0 else "incomplete"
                            metrics = PerformanceEvaluator.calculate_metrics(schedule, cluster)
                            row.update(metrics)
                            histories.append({"workload": key, "algorithm": algo, "seed": seed, "history": history})
                        except Exception as exc:
                            row.update(status="error", error=repr(exc))
                        row["wall_seconds"] = time.perf_counter()-start
                        rows.append(row)
                        print(key, algo, seed, row["status"], flush=True)
                        save()

if __name__ == "__main__":
    main()
