"""Hugging Face Dataset persistence facade backed by StorageManager (Fase 0.4)."""

from __future__ import annotations

import logging
from typing import Any

from nba_stats.config import Settings
from nba_stats.data.storage import (
    RemoteStorageBackend,
    StartupRecoveryResult,
    StorageManager,
    SyncResult,
)

logger = logging.getLogger(__name__)


class HFStorageSync:
    """Facade around StorageManager for backward compatibility and HF Dataset sync.

    Delegates startup recovery, consistent DuckDB snapshotting, manifest publishing,
    optimistic concurrency control (parent_commit), retries, and state tracking to
    `StorageManager`.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        backend: RemoteStorageBackend | None = None,
    ) -> None:
        self.settings = settings
        self.manager = StorageManager(settings=settings, backend=backend)
        self.repo_id = self.manager.repo_id
        self.token = self.manager.token

    @property
    def enabled(self) -> bool:
        return self.manager.remote_enabled

    def initialize_on_startup(self) -> StartupRecoveryResult:
        return self.manager.initialize_on_startup()

    def pull_on_startup(self) -> bool:
        """Download, verify, and install remote DuckDB and model artifacts on startup."""
        res = self.manager.initialize_on_startup()
        return res.ok

    def mark_dirty(self, reason: str, *, critical: bool = True) -> int:
        return self.manager.mark_dirty(reason, critical=critical)

    def assert_writes_allowed(self) -> None:
        self.manager.assert_writes_allowed()

    def sync_to_remote(
        self,
        commit_message: str = "Sync nba.duckdb",
        *,
        operation_id: str | None = None,
        target_generation: int | None = None,
        force: bool = False,
    ) -> SyncResult:
        return self.manager.sync_to_remote(
            commit_message=commit_message,
            operation_id=operation_id,
            target_generation=target_generation,
            force=force,
        )

    def push_db(self, commit_message: str = "Sync nba.duckdb") -> bool:
        """Flush DuckDB WAL and atomically publish verified snapshot + manifest."""
        res = self.manager.sync_to_remote(commit_message=commit_message)
        return res.durable

    def get_status(self) -> dict[str, Any]:
        return self.manager.get_status()

    def get_public_health_flags(self) -> dict[str, Any]:
        return self.manager.get_public_health_flags()

    def _get_api(self):
        from huggingface_hub import HfApi

        return HfApi(token=self.token)

    def push_all(self, commit_message: str = "Upload initial NBA Stats data & models") -> bool:
        """Upload `data/warehouse/nba.duckdb` (+ manifest), `data/raw/`, and `artifacts/models/`."""
        if not self.enabled:
            raise ValueError(
                "Configurá HF_DATASET_REPO y HF_TOKEN en tu .env o variables de entorno."
            )

        api = self._get_api()
        api.create_repo(
            repo_id=self.repo_id,
            repo_type="dataset",
            private=True,
            exist_ok=True,
        )

        uploaded = False
        if self.settings.duckdb_path.exists():
            res = self.manager.sync_to_remote(
                commit_message=f"{commit_message} (nba.duckdb)",
                force=True,
            )
            if not res.durable:
                raise RuntimeError(f"Error publicando nba.duckdb: {res.error}")
            uploaded = True

        if self.settings.models_dir.exists():
            api.upload_folder(
                folder_path=str(self.settings.models_dir),
                path_in_repo="artifacts/models",
                repo_id=self.repo_id,
                repo_type="dataset",
                commit_message=f"{commit_message} (models)",
            )
            uploaded = True

        if self.settings.raw_dir.exists():
            api.upload_folder(
                folder_path=str(self.settings.raw_dir),
                path_in_repo="data/raw",
                repo_id=self.repo_id,
                repo_type="dataset",
                commit_message=f"{commit_message} (raw)",
            )
            uploaded = True

        return uploaded
