"""Cross-machine reproducibility verification before running/merging distributed shards."""
import json
import platform
import sys
from pathlib import Path

import torch

ROOT = Path(__file__).resolve().parent
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import DEFAULT_CLUSTER_CONFIG
from app.workload.workload_generator import WorkloadGenerator
import tests.run_final_benchmark as rfb


def main():
    torch.set_num_threads(1)
    ref_path = ROOT / "distributed_manifests/reference_repro_checks.json"
    refs = json.loads(ref_path.read_text(encoding="utf-8"))
    cluster = dict(DEFAULT_CLUSTER_CONFIG)

    tol = 1e-4
    numeric_fields = [
        "makespan", "avg_waiting_time", "max_waiting_time",
        "cpu_utilization", "memory_utilization", "gpu_utilization",
        "overall_utilization", "sla_violation_count", "sla_violation_rate",
        "total_cost", "efficiency_score",
    ]
    jobs_cache, tr_s_cache, tr_m_cache = {}, {}, {}
    results = []
    exact_count = 0

    for ref in refs:
        scen, nj, ws = ref["scenario"], int(ref["jobs"]), int(ref["workload_seed"])
        algo, asd, wkey = ref["algorithm"], int(ref["seed"]), ref["workload"]
        if wkey not in jobs_cache:
            jobs_cache[wkey] = WorkloadGenerator.generate_scenario(scen, nj, ws)
            tr_s_cache[wkey] = [WorkloadGenerator.generate_scenario(scen, nj, 10000 + ws)]
            tr_m_cache[wkey] = [WorkloadGenerator.generate_scenario(scen, nj, 10000 + ws + 100 * k) for k in range(5)]

        is_enh = algo in rfb.RL_ENHANCED_ALGOS
        row, _, _, ver = rfb.run_single_experiment(
            workload_key=wkey, scenario=scen, n=nj, workload_seed=ws, algo=algo, seed=asd,
            jobs=jobs_cache[wkey],
            train_workloads=tr_m_cache[wkey] if is_enh else tr_s_cache[wkey],
            train_seeds=[10000 + ws + 100 * k for k in range(5)] if is_enh else [10000 + ws],
            cluster=cluster,
        )
        diffs = {f: round(abs(float(row[f]) - float(ref[f])), 6) for f in numeric_fields if abs(float(row[f]) - float(ref[f])) > tol}
        is_exact = (not diffs) and ver["valid"]
        if is_exact:
            exact_count += 1
        results.append({"algorithm": algo, "exact": is_exact, "valid": ver["valid"], "diffs": diffs, "wall_seconds": row["wall_seconds"]})
        print(f"  {algo:20s}: {'EXACT' if is_exact else 'DIFF'} | eff={row['efficiency_score']} (ref={ref['efficiency_score']}) | valid={ver['valid']} | wall={row['wall_seconds']:.3f}s")

    out_rep = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "torch": torch.__version__,
        "exact_matches": exact_count,
        "total_checks": len(refs),
        "all_valid": all(r["valid"] for r in results),
        "details": results,
    }
    out_p = ROOT / "repro_verification.json"
    out_p.write_text(json.dumps(out_rep, indent=2), encoding="utf-8")
    print(f"Reproducibility summary: {exact_count}/{len(refs)} exact matches within {tol}, all_valid={out_rep['all_valid']}")


if __name__ == "__main__":
    main()
