"""Package, verify, stage, and (when explicitly authorized) publish/download candidate models."""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

from nba_stats.ml.registry import load_registry, sha256_file, verify_artifact_directory

FORBIDDEN_REMOTE_PREFIXES = (
    "data/warehouse/",
    "artifacts/models/",
)


def _remote_prefix_for(model_id: str) -> str:
    prefix = f"artifacts/candidates/{model_id}/"
    if any(prefix.startswith(bad) for bad in FORBIDDEN_REMOTE_PREFIXES):
        raise ValueError(f"Forbidden remote prefix: {prefix}")
    return prefix


def stage_candidate_bundle(
    model_id: str,
    source_models_dir: Path,
    staging_dir: Path,
    *,
    cohort_manifest_path: Path | None = None,
    registry_path: Path | None = None,
) -> dict:
    """Verify all registered hashes and assemble an immutable local staging bundle outside Git."""
    repo = Path(__file__).resolve().parents[1]
    if staging_dir.resolve().is_relative_to(repo):
        raise ValueError("Staging directory must be outside the Git repository.")

    registry = load_registry(registry_path)
    entry = registry.get_model(model_id)
    check = verify_artifact_directory(source_models_dir, entry)
    if not check["ok"]:
        raise ValueError(f"Artifact verification failed: {json.dumps(check)}")

    staging_dir.mkdir(parents=True, exist_ok=True)
    checksum_lines: list[str] = []
    copied_files: list[str] = []
    for filename, expected_sha in sorted(entry.artifact_sha256.items()):
        dst = staging_dir / filename
        shutil.copy2(source_models_dir / filename, dst)
        actual = sha256_file(dst)
        if actual != expected_sha:
            raise ValueError(f"Post-copy checksum mismatch for {filename}")
        checksum_lines.append(f"{actual}  {filename}")
        copied_files.append(filename)

    manifest_sha = None
    if cohort_manifest_path is not None:
        manifest_sha = sha256_file(cohort_manifest_path)
        if entry.evaluation_manifest_sha256 and manifest_sha != entry.evaluation_manifest_sha256:
            raise ValueError("Cohort manifest SHA-256 does not match registry entry.")
        shutil.copy2(cohort_manifest_path, staging_dir / "cohort_manifest.json")
        checksum_lines.append(f"{manifest_sha}  cohort_manifest.json")
        copied_files.append("cohort_manifest.json")

    bundle_manifest = {
        "model_id": entry.model_id,
        "status": entry.status,
        "packaged_at_utc": datetime.now(UTC).isoformat(),
        "remote_prefix": _remote_prefix_for(entry.model_id),
        "immutable": True,
        "overwrites_production_files": False,
        "training_code_sha": entry.training_code_sha,
        "data_snapshot_commit": entry.data_snapshot_commit,
        "data_snapshot_sha256": entry.data_snapshot_sha256,
        "evaluation_manifest_sha256": manifest_sha or entry.evaluation_manifest_sha256,
        "feature_contract": entry.feature_contract,
        "features_config_sha256": entry.features_config_sha256,
        "artifact_sha256": entry.artifact_sha256,
        "files": sorted(copied_files),
    }
    (staging_dir / "candidate_manifest.json").write_text(
        json.dumps(bundle_manifest, indent=2), encoding="utf-8"
    )
    (staging_dir / "SHA256SUMS.txt").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
    return bundle_manifest


def publish_bundle_to_hf(
    bundle_dir: Path,
    model_id: str,
    *,
    repo_id: str = "gonzalo-agostino/nba-stats-data",
    confirm_hf_write: bool = False,
) -> dict:
    """Upload an immutable candidate bundle to a private HF dataset prefix without touching prod."""
    prefix = _remote_prefix_for(model_id)
    if not confirm_hf_write:
        return {
            "published": False,
            "dry_run": True,
            "repo_id": repo_id,
            "remote_prefix": prefix,
            "message": "Dry run only. Pass --publish --confirm-hf-write after owner authorization.",
        }

    from huggingface_hub import HfApi

    api = HfApi()
    existing = api.list_repo_files(repo_id, repo_type="dataset")
    conflicts = [f for f in existing if f.startswith(prefix)]
    if conflicts:
        raise FileExistsError(
            f"Remote candidate prefix {prefix} already exists ({len(conflicts)} files); immutable upload aborted."
        )
    commit_info = api.upload_folder(
        folder_path=str(bundle_dir),
        path_in_repo=prefix.rstrip("/"),
        repo_id=repo_id,
        repo_type="dataset",
        commit_message=f"Add immutable candidate model bundle {model_id}",
    )
    return {
        "published": True,
        "dry_run": False,
        "repo_id": repo_id,
        "remote_prefix": prefix,
        "commit_url": str(getattr(commit_info, "commit_url", "")),
    }


def download_and_verify_candidate(
    model_id: str,
    dest_dir: Path,
    *,
    repo_id: str = "gonzalo-agostino/nba-stats-data",
    registry_path: Path | None = None,
) -> dict:
    """Recover a candidate model bundle from private HF on any machine and verify all SHA-256 hashes."""
    from huggingface_hub import hf_hub_download

    registry = load_registry(registry_path)
    entry = registry.get_model(model_id)
    prefix = _remote_prefix_for(model_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    for filename in sorted(entry.artifact_sha256):
        cached = Path(hf_hub_download(repo_id, f"{prefix}{filename}", repo_type="dataset"))
        shutil.copy2(cached, dest_dir / filename)
    check = verify_artifact_directory(dest_dir, entry)
    if not check["ok"]:
        raise ValueError(f"Downloaded candidate failed SHA-256 verification: {json.dumps(check)}")
    return check


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    stage_p = sub.add_parser("stage", help="Verify and stage candidate bundle locally (dry-run publish)")
    stage_p.add_argument("model_id")
    stage_p.add_argument("source_models_dir", type=Path)
    stage_p.add_argument("staging_dir", type=Path)
    stage_p.add_argument("--cohort-manifest", type=Path, default=None)
    stage_p.add_argument("--publish", action="store_true")
    stage_p.add_argument("--confirm-hf-write", action="store_true")
    stage_p.add_argument("--repo-id", default="gonzalo-agostino/nba-stats-data")

    dl_p = sub.add_parser("download", help="Download and SHA-256-verify candidate on any machine")
    dl_p.add_argument("model_id")
    dl_p.add_argument("dest_dir", type=Path)
    dl_p.add_argument("--repo-id", default="gonzalo-agostino/nba-stats-data")

    args = parser.parse_args()
    if args.command == "stage":
        bundle = stage_candidate_bundle(
            args.model_id,
            args.source_models_dir,
            args.staging_dir,
            cohort_manifest_path=args.cohort_manifest,
        )
        pub = publish_bundle_to_hf(
            args.staging_dir,
            args.model_id,
            repo_id=args.repo_id,
            confirm_hf_write=bool(args.publish and args.confirm_hf_write),
        )
        print(json.dumps({"bundle": bundle, "publish": pub}, indent=2))
    elif args.command == "download":
        res = download_and_verify_candidate(args.model_id, args.dest_dir, repo_id=args.repo_id)
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
