"""Production experiment runner for PECCAVI.

The YAML file is the source of truth. It expands experiment definitions across
models and seeds, writes resolved per-job configs, and resumes jobs from the
last atomic checkpoint after interruption.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

def yaml_module():
    try:
        import yaml
        return yaml
    except ImportError as exc:
        raise SystemExit("PyYAML is required. Install dependencies from requirements.txt") from exc

ROOT = Path(__file__).resolve().parents[1]


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def atomic_write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, default=str)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def atomic_write_yaml(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        yaml_module().safe_dump(value, handle, sort_keys=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def git_revision() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
    except Exception:
        return "unknown"


def load_config(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        config = yaml_module().safe_load(handle) or {}
    if not isinstance(config, dict):
        raise ValueError("The production config must contain a YAML mapping")
    return config


def validate_config(config: dict) -> None:
    required = ("run", "models", "experiments", "seeds")
    missing = [key for key in required if key not in config]
    if missing:
        raise ValueError(f"Missing required config sections: {', '.join(missing)}")

    if not isinstance(config["models"], dict) or not config["models"]:
        raise ValueError("models must be a non-empty mapping")
    if not isinstance(config["experiments"], list) or not config["experiments"]:
        raise ValueError("experiments must be a non-empty list")
    if not config["seeds"]:
        raise ValueError("seeds must contain at least one seed")

    for experiment in config["experiments"]:
        if not experiment.get("name"):
            raise ValueError("Every experiment needs a name")
        if experiment.get("mode") not in {
            "train", "kgw", "sir", "dipmark", "synthid", "eval", "infer"
        }:
            raise ValueError(f"Unsupported mode in {experiment['name']}: {experiment.get('mode')}")
        model_ref = experiment.get("model", config["run"].get("default_model"))
        if isinstance(model_ref, str) and model_ref not in config["models"]:
            raise ValueError(
                f"Experiment {experiment['name']} references unknown model {model_ref}"
            )

        profile = deep_merge(config.get("defaults", {}), experiment)
        if experiment.get("mode") == "train":
            watermark_mode = profile.get("watermarking", {}).get("watermark_mode", "peccavi")
            policy = profile.get("policy_learning", {})
            generations = int(policy.get("generations", 0))
            batch_size = int(policy.get("batch_size", 10000))
            allow_partial = bool(policy.get("allow_partial_batch", False))
            if watermark_mode in {"peccavi", "peccavi_df"} and not allow_partial:
                if generations < batch_size:
                    raise ValueError(
                        f"Training experiment {experiment['name']} must run at least "
                        f"{batch_size} examples before updating the policy; got {generations}. "
                        "Set allow_partial_batch: true only for exploratory runs."
                    )

    batch_size = config.get("defaults", {}).get("policy_learning", {}).get("batch_size", 10000)
    if int(batch_size) < 1:
        raise ValueError("policy_learning.batch_size must be positive")


def resolve_profile(config: dict, experiment: dict, seed: int, job_name: str) -> dict:
    defaults = config.get("defaults", {})
    profile = deep_merge(defaults, experiment)

    model_ref = experiment.get("model", config["run"].get("default_model"))
    if isinstance(model_ref, str):
        profile["model"] = copy.deepcopy(config["models"][model_ref])
        profile["model_alias"] = model_ref
    elif isinstance(model_ref, dict):
        profile["model"] = copy.deepcopy(model_ref)
        profile["model_alias"] = "inline"
    else:
        raise ValueError(f"No model selected for experiment {experiment['name']}")

    profile.setdefault("policy_learning", {})
    profile["policy_learning"].setdefault(
        "batch_size",
        config.get("defaults", {}).get("policy_learning", {}).get("batch_size", 10000),
    )
    profile["seed"] = seed
    profile["job_name"] = job_name
    return profile


def job_name(experiment: dict, seed: int) -> str:
    raw = f"{experiment['name']}_seed{seed}"
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in raw)


def build_jobs(config: dict) -> list[dict]:
    jobs = []
    for experiment in config["experiments"]:
        for seed in config["seeds"]:
            name = job_name(experiment, int(seed))
            jobs.append({
                "name": name,
                "experiment": experiment["name"],
                "seed": int(seed),
                "mode": experiment["mode"],
                "profile": resolve_profile(config, experiment, int(seed), name),
            })
    return jobs


def status_path(job_dir: Path) -> Path:
    return job_dir / "status.json"


def read_status(job_dir: Path) -> dict:
    path = status_path(job_dir)
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}


def write_status(job_dir: Path, status: dict) -> None:
    atomic_write_json(status_path(job_dir), status)


def dataset_fingerprints() -> dict:
    result = {}
    dataset_dir = ROOT / "datasets"
    if not dataset_dir.exists():
        return result
    for path in sorted(dataset_dir.glob("*.csv")):
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        result[path.name] = {"sha256": digest.hexdigest(), "bytes": path.stat().st_size}
    return result

def environment_metadata(config_hash: str) -> dict:
    return {
        "created_at": now_utc(),
        "git_commit": git_revision(),
        "python": sys.version,
        "platform": platform.platform(),
        "processor": platform.processor(),
        "config_hash": config_hash,
        "datasets": dataset_fingerprints(),
    }


def run_job(job: dict, run_root: Path, config_hash: str, retries: int, resume: bool) -> dict:
    job_dir = run_root / "experiments" / job["name"]
    output_path = job_dir / "outputs" / "summary.json"
    resolved_config_path = job_dir / "resolved_config.yaml"
    log_path = job_dir / "stdout.log"
    job_dir.mkdir(parents=True, exist_ok=True)

    resolved_profile = copy.deepcopy(job["profile"])
    watermarking = resolved_profile.get("watermarking", {})
    sir_checkpoint = watermarking.get("checkpoint_path")
    if sir_checkpoint and not Path(sir_checkpoint).is_absolute():
        watermarking["checkpoint_path"] = str(job_dir / sir_checkpoint)
    atomic_write_yaml(resolved_config_path, {"profiles": {job["name"]: resolved_profile}})
    atomic_write_json(job_dir / "environment.json", environment_metadata(config_hash))

    previous = read_status(job_dir)
    if previous.get("status") == "completed" and output_path.exists():
        print(f"[SKIP] {job['name']} is already completed")
        return previous

    status = {
        "job": job["name"],
        "experiment": job["experiment"],
        "seed": job["seed"],
        "mode": job["mode"],
        "status": "pending",
        "attempt": int(previous.get("attempt", 0)),
        "config_hash": config_hash,
        "datasets": dataset_fingerprints(),
        "output": str(output_path),
        "updated_at": now_utc(),
    }
    write_status(job_dir, status)

    command = [
        sys.executable,
        "main.py",
        "--mode", job["mode"],
        "--profile", job["name"],
        "--config-file", str(resolved_config_path),
        "--output", str(output_path),
        "--seed", str(job["seed"]),
        "--run-dir", str(job_dir),
    ]
    checkpoint = job_dir / "checkpoints" / "theta_checkpoint.json"
    alpha_checkpoint = job_dir / "checkpoints" / "alpha_checkpoint.json"
    if resume and (checkpoint.exists() or alpha_checkpoint.exists()):
        command.append("--resume")

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"

    last_error = None
    for attempt in range(status["attempt"] + 1, retries + 2):
        status.update({
            "status": "running",
            "attempt": attempt,
            "started_at": now_utc(),
            "updated_at": now_utc(),
        })
        write_status(job_dir, status)
        print(f"[RUN] {job['name']} attempt {attempt}")

        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"\n===== attempt {attempt} started {now_utc()} =====\n")
            log.flush()
            process = subprocess.run(
                command,
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
            )

        if process.returncode == 0 and output_path.exists():
            status.update({
                "status": "completed",
                "returncode": 0,
                "completed_at": now_utc(),
                "updated_at": now_utc(),
            })
            write_status(job_dir, status)
            print(f"[DONE] {job['name']}")
            return status

        last_error = f"exit_code={process.returncode}; output_exists={output_path.exists()}"
        status.update({
            "status": "retrying" if attempt <= retries else "failed",
            "returncode": process.returncode,
            "error": last_error,
            "updated_at": now_utc(),
        })
        write_status(job_dir, status)
        print(f"[FAIL] {job['name']}: {last_error}")

    return status


def acquire_lock(run_root: Path):
    lock = run_root / ".runner.lock"
    run_root.mkdir(parents=True, exist_ok=True)
    try:
        handle = lock.open("x", encoding="utf-8")
        handle.write(f"pid={os.getpid()} started={now_utc()}\n")
        handle.flush()
        return handle
    except FileExistsError:
        raise RuntimeError(f"Run is already locked: {lock}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Resumable PECCAVI production runner")
    parser.add_argument("--config", default="configs/production.yaml")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()

    config_path = (ROOT / args.config).resolve()
    config = load_config(config_path)
    validate_config(config)

    config_hash = canonical_hash(config)
    run_cfg = config["run"]
    run_id = args.run_id or run_cfg.get("id") or datetime.now().strftime("%Y%m%d_%H%M%S")
    run_root = (ROOT / run_cfg.get("output_dir", "runs") / run_id).resolve()
    jobs = build_jobs(config)

    if args.list:
        for job in jobs:
            print(f"{job['name']}: mode={job['mode']} model={job['profile']['model'].get('backbone')}")
        return 0

    run_root.mkdir(parents=True, exist_ok=True)
    atomic_write_yaml(run_root / "resolved_run.yaml", config)
    atomic_write_json(run_root / "manifest.json", {
        "run_id": run_id,
        "config": str(config_path),
        "config_hash": config_hash,
        "datasets": dataset_fingerprints(),
        "git_commit": git_revision(),
        "created_at": now_utc(),
        "jobs": [job["name"] for job in jobs],
    })

    if args.dry_run:
        for job in jobs:
            print(f"[DRY-RUN] {job['name']} -> {job['profile']['model'].get('backbone')}")
        return 0

    lock_handle = acquire_lock(run_root)
    try:
        max_retries = int(run_cfg.get("max_retries", 1))
        use_resume = args.resume or bool(run_cfg.get("resume", True))
        results = []
        for job in jobs:
            results.append(run_job(job, run_root, config_hash, max_retries, use_resume))

        failed = [result for result in results if result.get("status") != "completed"]
        atomic_write_json(run_root / "final_status.json", {
            "run_id": run_id,
            "completed": len(results) - len(failed),
            "failed": len(failed),
            "finished_at": now_utc(),
            "jobs": results,
        })
        return 1 if failed else 0
    finally:
        lock_handle.close()
        try:
            (run_root / ".runner.lock").unlink()
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())

