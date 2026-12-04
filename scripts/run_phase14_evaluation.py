"""Run the frozen Phase 1.4 real-data evaluation pipeline into an isolated directory."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from nba_stats.config import load_features_config, load_training_config
from nba_stats.ml.phase14_evaluation import EvaluationConfig, run_phase14_evaluation


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Path to local frozen nba.duckdb snapshot")
    parser.add_argument("manifest", type=Path, help="Path to materialized cohort_manifest.json")
    parser.add_argument("output_dir", type=Path, help="Output directory outside the repository")
    parser.add_argument(
        "--legacy-models-dir",
        type=Path,
        default=None,
        help="Optional isolated legacy models directory for descriptive reference only",
    )
    parser.add_argument(
        "--cached-features",
        type=Path,
        default=None,
        help="Optional Parquet cache path outside the repository to reuse causal v1 features",
    )
    parser.add_argument("--n-jobs", type=int, default=4, help="CPU thread limit for LightGBM/DuckDB")
    parser.add_argument("--n-dev-folds", type=int, default=5, help="Walk-forward folds on development")
    parser.add_argument("--embargo-days", type=int, default=1, help="Minimum calendar days embargo before each fold")
    parser.add_argument("--bootstrap-replicas", type=int, default=2000, help="Cluster bootstrap replicas by game_date")
    parser.add_argument("--bootstrap-seed", type=int, default=20261204, help="Fixed bootstrap RNG seed")
    args = parser.parse_args()

    repo = Path(__file__).resolve().parents[1]
    out_resolved = args.output_dir.resolve()
    if out_resolved.is_relative_to(repo):
        parser.error("Output directory must be outside the repository.")

    features_cfg = load_features_config()
    training_cfg = load_training_config()
    eval_cfg = EvaluationConfig(
        n_dev_folds=args.n_dev_folds,
        embargo_days=args.embargo_days,
        bootstrap_replicas=args.bootstrap_replicas,
        bootstrap_seed=args.bootstrap_seed,
        n_jobs=args.n_jobs,
    )
    report = run_phase14_evaluation(
        snapshot_path=args.snapshot,
        manifest_path=args.manifest,
        output_dir=out_resolved,
        legacy_models_dir=args.legacy_models_dir,
        cached_features_path=args.cached_features,
        eval_cfg=eval_cfg,
        training_cfg=training_cfg,
        features_cfg=features_cfg,
        repo_root=repo,
    )
    print(json.dumps({
        "resources": report["resources"],
        "coverage_diagnostics": report["coverage_diagnostics"],
        "candidate_selection_from_development": report["candidate_selection_from_development"],
        "results_path": str(out_resolved / "phase14_results.json"),
    }, indent=2))


if __name__ == "__main__":
    main()
