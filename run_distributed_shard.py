"""Cross-platform shard runner for GitHub Actions and Kaggle CPU Notebooks."""
import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import pandas as pd


def detect_workers(override: int = None) -> dict:
    cores = os.cpu_count() or 2
    ram_mb = None
    if platform.system().lower() == "linux":
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        ram_mb = round(int(line.split()[1]) / 1024.0, 1)
                        break
        except Exception:
            pass
    if override is not None:
        workers = max(1, override)
    else:
        # On 2-vCPU GitHub private runners -> 2 workers; on 4-vCPU public/Kaggle -> 2 or 3 workers safely
        core_cap = 2 if cores <= 4 else max(2, cores - 2)
        ram_cap = max(1, int(((ram_mb or 8192) - 1024) / 400))
        workers = max(1, min(core_cap, ram_cap, 8))
    return {"hostname": platform.node(), "platform": platform.platform(), "cores": cores, "avail_ram_mb": ram_mb, "workers": workers}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--shard-file", required=True, help="Path to shard JSON (e.g. distributed_manifests/gh_01.json)")
    parser.add_argument("--host-tag", required=True, help="e.g. github_actions_ubuntu or kaggle_cpu")
    parser.add_argument("--out", required=True, help="Output directory for this shard")
    parser.add_argument("--preseed-dir", default=None, help="Optional preseed dir (e.g. for BURSTY-250-1003)")
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--algo-seeds", nargs="+", type=int, default=None, help="Optional override (e.g. 10 for smoke test)")
    parser.add_argument("--zip-out", default=None, help="Optional ZIP file path to bundle shard output")
    args = parser.parse_args()

    hw = detect_workers(args.workers)
    tasks = json.loads(Path(args.shard_file).read_text(encoding="utf-8"))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "host_info.json").write_text(json.dumps({"host_tag": args.host_tag, **hw, "shard_file": args.shard_file, "tasks": len(tasks)}, indent=2), encoding="utf-8")

    num_w = min(hw["workers"], max(1, len(tasks)))
    buckets = [[] for _ in range(num_w)]
    for idx, t in enumerate(sorted(tasks, key=lambda x: (-x.get("ref_sec", x.get("est_sec", 0)), x["scenario"], x["jobs"], x["seed"]))):
        entry = {"scenario": t["scenario"], "jobs": int(t["jobs"]), "seed": int(t["seed"])}
        if "only_runs" in t:
            entry["only_runs"] = t["only_runs"]
        buckets[idx % num_w].append(entry)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND_DIR)
    env["OMP_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["NUMEXPR_NUM_THREADS"] = "1"

    procs = []
    for wi, btasks in enumerate(buckets, start=1):
        wdir = out / f"w{wi}"
        (wdir / "checkpoints").mkdir(parents=True, exist_ok=True)
        (wdir / "workloads").mkdir(parents=True, exist_ok=True)
        (wdir / "job_schedules").mkdir(parents=True, exist_ok=True)
        if args.preseed_dir and Path(args.preseed_dir).exists():
            ps = Path(args.preseed_dir)
            bkeys = {f"{t['scenario']}-{t['jobs']}-{t['seed']}" for t in btasks}
            prj = ps / "checkpoints/runs.jsonl"
            if prj.exists():
                for fname in ["runs.jsonl", "histories.jsonl", "verifications.jsonl"]:
                    src_f = ps / "checkpoints" / fname
                    if src_f.exists():
                        with src_f.open("r", encoding="utf-8") as fin, (wdir / "checkpoints" / fname).open("w", encoding="utf-8") as fout:
                            for line in fin:
                                if line.strip():
                                    rec = json.loads(line)
                                    if rec["workload"] in bkeys:
                                        fout.write(json.dumps(rec) + "\n")
                for cp in (ps / "job_schedules").glob("*.csv"):
                    df = pd.read_csv(cp)
                    sub = df[df["workload"].isin(bkeys)]
                    if not sub.empty:
                        sub.to_csv(wdir / "job_schedules" / cp.name, index=False)

        tf = out / f"w{wi}_tasks.json"
        tf.write_text(json.dumps(btasks, indent=2), encoding="utf-8")
        logf = (out / f"w{wi}.log").open("w", encoding="utf-8")
        cmd = [sys.executable, str(BACKEND_DIR / "tests/run_final_benchmark.py"), "--tasks-file", str(tf), "--out", str(wdir)]
        if args.algo_seeds:
            cmd.extend(["--algo-seeds"] + [str(s) for s in args.algo_seeds])
        p = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=logf, stderr=subprocess.STDOUT)
        procs.append((wi, p, logf))

    print(f"Launched {len(procs)} sub-workers for {args.shard_file} ({len(tasks)} datasets) on {args.host_tag} ({hw['cores']} cores)")
    t0 = time.time()
    while True:
        alive = sum(1 for _, p, _ in procs if p.poll() is None)
        done_cnt = 0
        for wi, _, _ in procs:
            rj = out / f"w{wi}/checkpoints/runs.jsonl"
            if rj.exists():
                done_cnt += sum(1 for l in rj.open("r", encoding="utf-8") if l.strip())
        print(f"[{time.strftime('%H:%M:%S')}] alive={alive}/{len(procs)} | checkpoint_rows={done_cnt} | elapsed={(time.time()-t0)/60:.1f}m", flush=True)
        if alive == 0:
            break
        time.sleep(30)

    exit_codes = []
    for wi, p, lf in procs:
        lf.close()
        exit_codes.append((wi, p.returncode))
        print(f"Sub-worker w{wi} exited with code {p.returncode}")

    # Stamp execution_host on newly generated runs (preserving preseeded host tag if present)
    for wi, _, _ in procs:
        rj = out / f"w{wi}/checkpoints/runs.jsonl"
        if rj.exists():
            updated = []
            for l in rj.open("r", encoding="utf-8"):
                if l.strip():
                    r = json.loads(l)
                    r.setdefault("execution_host", args.host_tag)
                    r.setdefault("execution_platform", hw["platform"])
                    updated.append(json.dumps(r))
            rj.write_text("\n".join(updated) + "\n", encoding="utf-8")

    if args.zip_out:
        zp = Path(args.zip_out)
        with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fp in sorted(out.rglob("*")):
                if fp.is_file():
                    zf.write(fp, fp.relative_to(out))
        print(f"Packaged shard output to {zp} ({zp.stat().st_size / (1024*1024):.2f} MB)")

    if any(code != 0 for _, code in exit_codes):
        sys.exit(1)


if __name__ == "__main__":
    main()
