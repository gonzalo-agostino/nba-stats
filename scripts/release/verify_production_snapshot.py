"""Verify a downloaded backup and rehearse pending migrations on a disposable copy."""

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from nba_stats.data.migrations import MIGRATIONS, run_migrations
from nba_stats.data.preservation import validate_references
from nba_stats.data.storage import StorageManifest


def identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def verify_snapshot(source: Path, manifest: StorageManifest) -> dict:
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if source.stat().st_size != manifest.size_bytes or digest != manifest.sha256:
        raise ValueError("The backup differs from the manifest size or SHA-256")

    expected = [version for version, _, _ in MIGRATIONS]
    with duckdb.connect(str(source), read_only=True) as before:
        applied = [row[0] for row in before.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()]
        if sorted(manifest.applied_migrations) != applied or applied != expected[:len(applied)]:
            raise ValueError("The manifest or backup contains an unexpected migration sequence")
        if len(applied) < 2:
            raise ValueError("This rehearsal requires migrations 001 and 002 already applied")
        tables = [row[0] for row in before.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_type = 'BASE TABLE' ORDER BY table_name"
        ).fetchall()]
        counts = {
            name: before.execute(f"SELECT count(*) FROM main.{identifier(name)}").fetchone()[0]
            for name in tables
        }
        for name, count in manifest.record_counts.items():
            if counts.get(name) != count:
                raise ValueError(f"Manifest count mismatch in {name}")
        for table in ("tracked_picks", "tracked_parlays", "grading_audit_log", "idempotency_keys"):
            if table not in counts:
                raise ValueError(f"Required table missing: {table}")

    with TemporaryDirectory(prefix="nba-snapshot-rehearsal-") as directory:
        copy = Path(directory) / "rehearsal.duckdb"
        shutil.copyfile(source, copy)
        with duckdb.connect(str(copy)) as rehearsal:
            newly_applied = run_migrations(rehearsal)
            if newly_applied != expected[len(applied):] or run_migrations(rehearsal):
                raise ValueError("The migration sequence or idempotency check failed")
        validate_references(copy)
        with duckdb.connect(str(copy), read_only=True) as rehearsal:
            source_path = str(source).replace("'", "''")
            rehearsal.execute(f"ATTACH '{source_path}' AS baseline (READ_ONLY)")
            for name in tables:
                table = identifier(name)
                baseline = f"baseline.main.{table}"
                after = f"main.{table}"
                columns = ", ".join(identifier(column[0]) for column in rehearsal.execute(
                    f"DESCRIBE SELECT * FROM {baseline}"
                ).fetchall())
                source_query = f"SELECT {columns} FROM {baseline}"
                after_query = f"SELECT {columns} FROM {after}"
                if name == "schema_migrations":
                    after_query += " WHERE version IN (SELECT version FROM baseline.main.schema_migrations)"
                for left, right in ((source_query, after_query), (after_query, source_query)):
                    if rehearsal.execute(f"SELECT 1 FROM ({left} EXCEPT ALL {right}) LIMIT 1").fetchone():
                        raise ValueError(f"Historical data mismatch in {name}")

    return {
        "backup_sha256": digest,
        "size_bytes": manifest.size_bytes,
        "migrations_before": applied,
        "migrations_rehearsed": newly_applied,
        "second_run": [],
        "preserved_row_counts": counts,
        "referential_checks": "PASS",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    manifest = StorageManifest.from_json_bytes(args.manifest.read_bytes())
    print(json.dumps(verify_snapshot(args.backup.resolve(strict=True), manifest), indent=2))
