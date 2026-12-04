"""Lightweight versioned model registry and artifact integrity verification (Phase 1.5)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

ModelStatus = Literal["legacy", "candidate", "shadow", "active", "archived"]
StatMethod = Literal[
    "lgbm_v1",
    "lgbm_legacy",
    "median_l10",
    "derived_sum_of_components",
    "not_evaluated_legacy_only",
]

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parents[3] / "configs" / "model_registry.json"


class StatSelectionPolicy(BaseModel):
    method: StatMethod
    decision_status: str
    is_median_not_mean: bool = False
    note: str = ""


class RotationPolicyRecord(BaseModel):
    primary_reference: str = "raw"
    experimental_variants: list[str] = Field(
        default_factory=lambda: ["budget", "wowy", "availability_role", "full"]
    )
    role_multipliers_enabled_by_default: bool = False
    ex_post_inputs_forbidden: bool = True
    note: str = ""


class ModelRegistryEntry(BaseModel):
    model_id: str
    status: ModelStatus
    training_code_sha: str | None = None
    data_snapshot_commit: str
    data_snapshot_sha256: str
    evaluation_manifest_sha256: str | None = None
    feature_contract: str
    features_config_sha256: str | None = None
    hyperparameters: dict[str, Any] = Field(default_factory=dict)
    seeds: dict[str, Any] = Field(default_factory=dict)
    train_max_date: str | None = None
    train_rows: int | None = None
    selected_iterations: dict[str, int] = Field(default_factory=dict)
    artifact_location: str
    artifact_remote_commit: str | None = None
    internal_embargo_policy: str | None = None
    artifact_sha256: dict[str, str]
    metrics_development: dict[str, dict[str, Any]] = Field(default_factory=dict)
    metrics_holdout: dict[str, dict[str, Any]] = Field(default_factory=dict)
    rotation_policy: RotationPolicyRecord = Field(default_factory=RotationPolicyRecord)
    stat_selection: dict[str, StatSelectionPolicy] = Field(default_factory=dict)
    dependency_versions: dict[str, str] = Field(default_factory=dict)
    notes: str = ""


class ModelRegistry(BaseModel):
    schema_version: int = 1
    active_model_id: str
    shadow_model_ids: list[str] = Field(default_factory=list)
    models: dict[str, ModelRegistryEntry]

    def get_model(self, model_id: str) -> ModelRegistryEntry:
        if model_id not in self.models:
            raise KeyError(f"Unknown model_id in registry: {model_id!r}")
        return self.models[model_id]

    def get_active(self) -> ModelRegistryEntry:
        return self.get_model(self.active_model_id)

    def get_shadow_models(self) -> list[ModelRegistryEntry]:
        return [self.get_model(mid) for mid in self.shadow_model_ids if mid in self.models]


def load_registry(path: Path | None = None) -> ModelRegistry:
    registry_path = path or DEFAULT_REGISTRY_PATH
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    registry = ModelRegistry.model_validate(payload)
    if registry.active_model_id not in registry.models:
        raise ValueError(f"active_model_id {registry.active_model_id!r} missing from registry models.")
    return registry


def sha256_file(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def verify_artifact_directory(model_dir: Path, entry: ModelRegistryEntry) -> dict[str, Any]:
    """Fail-closed SHA-256 verification of every expected artifact file for a registered model."""
    missing: list[str] = []
    mismatched: dict[str, dict[str, str]] = {}
    verified: dict[str, str] = {}

    for filename, expected_sha in sorted(entry.artifact_sha256.items()):
        file_path = model_dir / filename
        if not file_path.is_file():
            missing.append(filename)
            continue
        actual_sha = sha256_file(file_path)
        if actual_sha != expected_sha:
            mismatched[filename] = {"expected": expected_sha, "actual": actual_sha}
        else:
            verified[filename] = actual_sha

    ok = not missing and not mismatched and len(verified) == len(entry.artifact_sha256)
    return {
        "ok": ok,
        "model_id": entry.model_id,
        "verified_count": len(verified),
        "expected_count": len(entry.artifact_sha256),
        "missing": missing,
        "mismatched": mismatched,
    }


def resolve_stat_policy(entry: ModelRegistryEntry, stat: str) -> StatSelectionPolicy:
    """Return the explicit per-stat prediction method policy for a registered model."""
    key = stat.lower()
    if key in entry.stat_selection:
        return entry.stat_selection[key]
    if key in {"fg3m", "3pm"}:
        return StatSelectionPolicy(
            method="not_evaluated_legacy_only",
            decision_status="not_evaluated",
            note="3PM was not evaluated in Phase 1.4 and must not be claimed improved.",
        )
    return StatSelectionPolicy(
        method="lgbm_legacy" if entry.feature_contract == "legacy-unversioned" else "lgbm_v1",
        decision_status="default_contract",
    )
