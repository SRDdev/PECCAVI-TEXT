"""
eval/confidence_intervals.py
Computes mean ± 95% CI across seeds, Wilson 95% score CIs for proportions,
leaderboard noise floor / 80% power bounds, and paired/exact significance tests
(McNemar's exact, Fisher's exact, Wilcoxon signed-rank).

Groups result files by experiment name (prefix before _s<seed>.json) and
prints a table with mean and 95% confidence interval for each metric.

Usage:
    python eval/confidence_intervals.py results/peccavi_s*.json results/kgw_s*.json
    python eval/confidence_intervals.py results/*.json
"""

from __future__ import annotations
import json
import math
import sys
import re
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

METRICS = [
    ("auc_roc",           "AUC-ROC"),
    ("tpr_at_1fpr",       "TPR@1%FPR"),
    ("ppl_ratio",         "PPL ratio"),
    ("avg_readability",   "Readability"),
    ("avg_retention_rate","Retention"),
    ("false_positive_rate","FPR@z4"),
]

PROPORTION_METRICS = {"tpr_at_1fpr", "false_positive_rate", "avg_retention_rate"}

# t* values for 95% CI: index = n-2 (n=2→12.71, n=3→4.303, n=4→3.182)
T95 = {2: 12.706, 3: 4.303, 4: 3.182, 5: 2.776, 6: 2.571}


def wilson_ci(k: float, n: int, z: float = 1.959963984540054) -> Tuple[float, float, float]:
    """Exact Wilson 95% score interval for binomial proportion k / n."""
    if n <= 0:
        return float("nan"), float("nan"), float("nan")
    p = max(0.0, min(1.0, k / n))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    return p, max(0.0, center - half), min(1.0, center + half)


def leaderboard_noise_floor(p: float, n: int) -> Tuple[float, float]:
    """Return (standard_error, min_detectable_lift_80pct_power) for proportion p at sample size n."""
    if n <= 0:
        return float("nan"), float("nan")
    se = math.sqrt(max(0.0, p * (1.0 - p)) / n)
    return se, 2.80 * se


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar's test p-value from discordant counts (b, c)."""
    n = b + c
    if n == 0:
        return 1.0
    m = min(b, c)
    try:
        from scipy.stats import binomtest
        return float(binomtest(m, n, p=0.5, alternative="two-sided").pvalue)
    except ImportError:
        tail = sum(math.comb(n, i) for i in range(m + 1)) / (2.0 ** n)
        return min(1.0, 2.0 * tail)


def fisher_exact_2x2(a: int, b: int, c: int, d: int) -> float:
    """Two-sided Fisher's exact test p-value for a 2x2 contingency table [[a, b], [c, d]]."""
    try:
        from scipy.stats import fisher_exact
        _, pval = fisher_exact([[a, b], [c, d]], alternative="two-sided")
        return float(pval)
    except ImportError:
        row1, row2, col1, total = a + b, c + d, a + c, a + b + c + d
        if total == 0:
            return 1.0
        def _hyper_p(x: int) -> float:
            return (math.comb(row1, x) * math.comb(row2, col1 - x)) / math.comb(total, col1)
        p_obs = _hyper_p(a)
        lo = max(0, col1 - row2)
        hi = min(row1, col1)
        return min(1.0, sum(_hyper_p(x) for x in range(lo, hi + 1) if _hyper_p(x) <= p_obs + 1e-12))


def wilcoxon_signed_rank(x: Sequence[float], y: Sequence[float]) -> float:
    """Two-sided Wilcoxon signed-rank p-value for paired skewed metrics (e.g. PPL ratio)."""
    if len(x) != len(y) or len(x) == 0:
        return float("nan")
    try:
        from scipy.stats import wilcoxon
        diffs = [a - b for a, b in zip(x, y) if a != b]
        if not diffs:
            return 1.0
        _, pval = wilcoxon(diffs, alternative="two-sided")
        return float(pval)
    except ImportError:
        return float("nan")


def _inner(data: dict) -> dict:
    keys = list(data.keys())
    if len(keys) == 1 and isinstance(data[keys[0]], dict):
        inner = data[keys[0]]
        if "watermark_mode" in inner or "auc_roc" in inner:
            return inner
    return data


def _ci95(values: List[float]) -> tuple:
    n = len(values)
    if n == 1:
        return values[0], float("nan")
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    se = math.sqrt(var / n)
    t = T95.get(n, 1.96)
    return mean, t * se


def _experiment_key(stem: str) -> str:
    """Strip trailing _s<digits> to group seeds together."""
    return re.sub(r"_s\d+$", "", stem)


def main():
    import glob as _glob
    raw_paths = sys.argv[1:]
    if not raw_paths:
        print("Usage: python eval/confidence_intervals.py <results.json> [...]")
        sys.exit(1)

    # Expand glob patterns (needed on Windows where the shell doesn't expand them)
    paths = []
    for p in raw_paths:
        expanded = _glob.glob(p)
        if expanded:
            paths.extend(expanded)
        else:
            paths.append(p)  # keep as-is; will fail with a clear error below

    groups: Dict[str, List[dict]] = defaultdict(list)
    for path in paths:
        p = Path(path)
        try:
            with open(p) as f:
                data = json.load(f)
            inner = _inner(data)
            key = _experiment_key(p.stem)
            groups[key].append(inner)
        except Exception as e:
            print(f"  SKIP {path}: {e}")

    col_w = 18
    print(f"\n{'Experiment':<30}" + "".join(f"  {label:<{col_w}}" for _, label in METRICS))
    print("-" * (30 + len(METRICS) * (col_w + 2)))

    for exp, records in sorted(groups.items()):
        row = f"{exp:<30}"
        for key, _ in METRICS:
            vals = [r[key] for r in records if isinstance(r.get(key), (int, float)) and r[key] == r[key]]
            if not vals:
                row += f"  {'—':<{col_w}}"
                continue
            mean, ci = _ci95(vals)
            if math.isnan(ci):
                cell = f"{mean:.3f}"
            else:
                cell = f"{mean:.3f}±{ci:.3f}"
            row += f"  {cell:<{col_w}}"
        print(row)

    # Wilson 95% score intervals & 80% power floor for proportion metrics when n_eval_samples is known
    wilson_rows = []
    for exp, records in sorted(groups.items()):
        n_samples = [
            int(r["n_eval_samples"])
            for r in records
            if isinstance(r.get("n_eval_samples"), (int, float)) and r["n_eval_samples"] > 0
        ]
        if not n_samples:
            continue
        total_n = sum(n_samples)
        cells = []
        for key, label in METRICS:
            if key not in PROPORTION_METRICS:
                continue
            vals = [
                (r[key], int(r["n_eval_samples"]))
                for r in records
                if isinstance(r.get(key), (int, float)) and r[key] == r[key]
                and isinstance(r.get("n_eval_samples"), (int, float)) and r["n_eval_samples"] > 0
            ]
            if not vals:
                cells.append(f"{'—':<22}")
                continue
            k_tot = sum(p * n for p, n in vals)
            n_tot = sum(n for _, n in vals)
            p_hat, lo, hi = wilson_ci(k_tot, n_tot)
            _, delta80 = leaderboard_noise_floor(p_hat, n_tot)
            cells.append(f"{p_hat:.3f} [{lo:.3f},{hi:.3f}] Δ80={delta80:.2f}")
        wilson_rows.append((exp, total_n, cells))

    if wilson_rows:
        prop_labels = [label for key, label in METRICS if key in PROPORTION_METRICS]
        print(f"\nWilson 95% Score CIs & 80% Power Floor (pooled N):")
        print(f"{'Experiment':<26} {'N':>6}  " + "  ".join(f"{lbl:<26}" for lbl in prop_labels))
        print("-" * (34 + len(prop_labels) * 28))
        for exp, total_n, cells in wilson_rows:
            print(f"{exp:<26} {total_n:>6}  " + "  ".join(f"{c:<26}" for c in cells))


if __name__ == "__main__":
    main()
