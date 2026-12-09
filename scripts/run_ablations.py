"""
scripts/run_ablations.py
Runs PECCAVI ablations and SOTA baselines in 4 resumable sets (or all at once),
saving results to a configurable directory (e.g. Google Drive) and combining them
into comparison tables, multi-seed confidence intervals, and ablation summaries.

Run from repo root:
    # Run in 4 sets (3 seeds each, auto-resumes if interrupted):
    python scripts/run_ablations.py --set 1 --results-dir /content/drive/MyDrive/peccavi_results
    python scripts/run_ablations.py --set 2 --results-dir /content/drive/MyDrive/peccavi_results
    python scripts/run_ablations.py --set 3 --results-dir /content/drive/MyDrive/peccavi_results
    python scripts/run_ablations.py --set 4 --results-dir /content/drive/MyDrive/peccavi_results

    # Combine all completed results from the 4 sets:
    python scripts/run_ablations.py --combine --results-dir /content/drive/MyDrive/peccavi_results
"""

from __future__ import annotations
import argparse
import glob
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

CONFIG_FILE = "configs/experiments.yaml"

EXPERIMENTS: List[Dict] = [
    # Set 1: SOTA Baselines (Part 1)
    {
        "name": "kgw_baseline",
        "profile": "kgw_baseline",
        "mode": "kgw",
        "output": "kgw_baseline.json",
        "seed": 42,
        "set": 1,
    },
    {
        "name": "sir_baseline",
        "profile": "sir_baseline",
        "mode": "sir",
        "output": "sir_baseline.json",
        "seed": 42,
        "set": 1,
    },
    # Set 2: SOTA Baselines (Part 2)
    {
        "name": "dipmark_baseline",
        "profile": "dipmark_baseline",
        "mode": "dipmark",
        "output": "dipmark_baseline.json",
        "seed": 42,
        "set": 2,
    },
    {
        "name": "synthid_baseline",
        "profile": "synthid_baseline",
        "mode": "synthid",
        "output": "synthid_baseline.json",
        "seed": 42,
        "set": 2,
    },
    # Set 3: PECCAVI Core
    {
        "name": "peccavi",
        "profile": "peccavi",
        "mode": "train",
        "output": "peccavi.json",
        "seed": 42,
        "set": 3,
    },
    {
        "name": "peccavi_distortion_free",
        "profile": "peccavi_distortion_free",
        "mode": "train",
        "output": "peccavi_df.json",
        "seed": 42,
        "set": 3,
    },
    # Set 4: Ablations
    {
        "name": "ablation_fixed_theta",
        "profile": "ablation_fixed_theta",
        "mode": "train",
        "output": "ablation_fixed_theta.json",
        "seed": 42,
        "set": 4,
    },
    {
        "name": "ablation_no_quality",
        "profile": "ablation_no_quality",
        "mode": "train",
        "output": "ablation_no_quality.json",
        "seed": 42,
        "set": 4,
    },
    {
        "name": "ablation_no_watermark",
        "profile": "ablation_no_watermark",
        "mode": "train",
        "output": "ablation_no_watermark.json",
        "seed": 42,
        "set": 4,
    },
]

DEFAULT_SEEDS = [42, 123, 7]


def _is_valid_result(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        return isinstance(data, dict) and len(data) > 0
    except Exception:
        return False


def _output_path(results_dir: Path, exp: dict, seed: int, multi_seed: bool) -> Path:
    stem = Path(exp["output"]).stem
    if multi_seed or seed != exp["seed"]:
        return results_dir / f"{stem}_s{seed}.json"
    return results_dir / exp["output"]


def run_experiment(
    exp: dict,
    seed: int,
    results_dir: Path,
    multi_seed: bool,
    force: bool = False,
) -> Path:
    out_path = _output_path(results_dir, exp, seed, multi_seed)
    if not force and _is_valid_result(out_path):
        print(f"  SKIP (already completed): {out_path}")
        return out_path

    run_dir = results_dir / "checkpoints" / f"{exp['name']}_s{seed}"
    run_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable, "main.py",
        "--mode", exp["mode"],
        "--output", str(out_path),
        "--config-file", CONFIG_FILE,
        "--profile", exp["profile"],
        "--seed", str(seed),
        "--run-dir", str(run_dir),
        "--resume",
    ]
    print(f"\n{'='*60}")
    print(f"  Running Set {exp['set']}: {exp['name']} (seed={seed})")
    print(f"  Config:  {CONFIG_FILE} [profile={exp['profile']}]")
    print(f"  Output:  {out_path}")
    print(f"  RunDir:  {run_dir} (resume enabled)")
    print(f"{'='*60}")
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        print(f"  WARNING: {exp['name']} (seed={seed}) exited with code {result.returncode}")
    return out_path


def combine_results(results_dir: Path, seeds: List[int], run_pareto: bool = False) -> None:
    pattern = str(results_dir / "*.json")
    all_json = sorted(
        f for f in glob.glob(pattern)
        if Path(f).name not in {"ablation_summary.json"}
        and _is_valid_result(Path(f))
    )
    if not all_json:
        print(f"No completed result JSONs found in {results_dir}")
        return

    print(f"\n{'='*60}")
    print(f"  Combining {len(all_json)} result files from {results_dir}...")
    print(f"{'='*60}")
    subprocess.run([sys.executable, "eval/compare.py"] + all_json, check=False)
    subprocess.run([sys.executable, "eval/confidence_intervals.py"] + all_json, check=False)

    summary_out = results_dir / "ablation_summary.json"
    subprocess.run(
        [sys.executable, "eval/ablation_summary.py", "--seeds"]
        + [str(s) for s in seeds]
        + ["--output", str(summary_out)],
        check=False,
    )

    if run_pareto:
        print("\n  Running Pareto sweep (KGW/SIR delta sweep for Figure 1)...")
        sweep_result = subprocess.run([sys.executable, "scripts/pareto_sweep.py"], check=False)
        if sweep_result.returncode == 0:
            subprocess.run([sys.executable, "eval/plot_pareto.py"], check=False)
        else:
            print("  WARNING: Pareto sweep failed — run manually: python scripts/pareto_sweep.py")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run PECCAVI ablations and baselines in 4 resumable sets.")
    p.add_argument(
        "--set",
        choices=["1", "2", "3", "4", "all"],
        default="all",
        help="Which experiment set to run (1=KGW+SIR, 2=DiPmark+SynthID, 3=PECCAVI+DF, 4=Ablations, all=all sets).",
    )
    p.add_argument(
        "--seeds",
        nargs="+",
        type=int,
        default=None,
        help="Seeds to run (default: 42 123 7, or 42 if --single-seed is set).",
    )
    p.add_argument(
        "--single-seed",
        action="store_true",
        help="Run only seed=42 (overridden by --seeds or SEED env var).",
    )
    p.add_argument(
        "--results-dir",
        type=str,
        default="results",
        help="Directory for output JSONs and checkpoints (e.g. /content/drive/MyDrive/peccavi_results).",
    )
    p.add_argument("--combine", action="store_true", help="Only combine existing results without running training.")
    p.add_argument("--run-pareto", action="store_true", help="Also run Pareto sweep and plot during combine.")
    p.add_argument("--force", action="store_true", help="Re-run even if output JSON already exists.")
    return p.parse_args()


def main():
    args = parse_args()
    results_dir = Path(args.results_dir)
    results_dir.mkdir(parents=True, exist_ok=True)

    # Resolve seeds (CLI flags take precedence; keep MULTI_SEED / SEED env vars compatible)
    if args.seeds is not None:
        seeds = args.seeds
    elif os.getenv("SEED") is not None:
        seeds = [int(os.getenv("SEED"))]
    elif args.single_seed:
        seeds = [42]
    elif os.getenv("MULTI_SEED") == "0":
        seeds = [42]
    else:
        seeds = list(DEFAULT_SEEDS)

    multi_seed = len(seeds) > 1

    if args.combine:
        combine_results(results_dir, seeds, run_pareto=args.run_pareto)
        return

    selected_exps = (
        EXPERIMENTS
        if args.set == "all"
        else [e for e in EXPERIMENTS if str(e["set"]) == args.set]
    )

    print(f"Running Set={args.set} | experiments={[e['name'] for e in selected_exps]} | seeds={seeds}")
    print(f"Results & checkpoints directory: {results_dir}")

    for exp in selected_exps:
        for seed in seeds:
            run_experiment(exp, seed=seed, results_dir=results_dir, multi_seed=multi_seed, force=args.force)

    if args.set == "all" or args.run_pareto:
        combine_results(results_dir, seeds, run_pareto=args.run_pareto)


if __name__ == "__main__":
    main()
