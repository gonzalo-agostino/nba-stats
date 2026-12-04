"""Explicit snapshot preservation policies. Unknown tables fail closed at publication.

Baseline signatures are derived from the checksum-verified, SHA-pinned remote DB,
not trusted manifest counts. No additional network requests are required.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import duckdb


@dataclass(frozen=True)
class Policy:
    kind: str
    mutable: tuple[str, ...] = ()
    allow_delete: bool = False


POLICIES = {
    name: Policy("mutable", allow_delete=True)
    for name in (
        "teams",
        "players",
        "games",
        "team_game_logs",
        "player_game_logs",
        "team_rosters",
        "ingestion_log",
        "prop_lines",
        "game_odds",
    )
}
POLICIES.update(
    {
        name: Policy("append_only")
        for name in (
            "schema_migrations",
            "grading_audit_log",
            "odds_observations",
            "injury_captures",
            "injury_observations",
            "prediction_runs",
            "prediction_snapshots",
            "prediction_market_bindings",
            "paper_trading_exclusions",
        )
    }
)
POLICIES.update(
    {
        name: Policy("availability")
        for name in (
            "odds_capture_availability",
            "injury_capture_availability",
            "prediction_run_availability",
        )
    }
)
# No expiry/TTL exists in schema or lookup; silently expiring keys would enable replay.
POLICIES["idempotency_keys"] = Policy("idempotency")
POLICIES["tracked_picks"] = Policy(
    "graded",
    (
        "status",
        "actual_value",
        "profit_units",
        "graded_at",
        "grading_method",
        "odds_source",
        "game_id",
    ),
)
POLICIES["tracked_parlays"] = Policy(
    "deletable",
    (
        "status",
        "legs_won",
        "legs_lost",
        "legs_void",
        "effective_odds",
        "profit_units",
        "graded_at",
    ),
    allow_delete=True,
)
POLICIES["prop_line_provenance"] = Policy("current_reference", allow_delete=True)
CRITICAL_TABLES = tuple(name for name, p in POLICIES.items() if p.kind != "mutable")
ALL_COUNTED_TABLES = tuple(POLICIES)
LEG_MUTABLE = {"status", "actual_value", "grading_method", "graded_at", "profit_units", "game_id"}


@dataclass
class TableBaseline:
    columns: tuple[str, ...]
    keys: tuple[str, ...]
    rows: dict[str, str]
    links: dict[str, tuple] | None = None
    deletions: frozenset[str] = frozenset()


def _encode(value):
    return json.dumps(value, default=str, sort_keys=True, separators=(",", ":"), allow_nan=True)


def capture(path: Path, previous=None):
    result = {}
    with duckdb.connect(str(path), read_only=True) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        unknown = tables - POLICIES.keys()
        if unknown:
            raise ValueError(f"Missing preservation policy: {sorted(unknown)}")
        for name in tables:
            policy = POLICIES[name]
            if policy.kind == "mutable" and name != "prop_lines":
                continue
            info = con.execute(f"PRAGMA table_info('{name}')").fetchall()
            columns = tuple(row[1] for row in info if row[1] not in policy.mutable)
            keys = tuple(row[1] for row in info if row[5])
            if previous and name in previous:
                columns = previous[name].columns
                keys = previous[name].keys
            if not keys:
                raise ValueError(f"Missing preservation key: {name}")
            reference_columns = ("game_id",) if name == "tracked_picks" else ()
            selected = tuple(dict.fromkeys(keys + columns + reference_columns))
            sql_cols = ",".join(f'"{col}"' for col in selected)
            rows = {}
            links = {}
            for row in con.execute(f'SELECT {sql_cols} FROM "{name}"').fetchall():
                values = dict(zip(selected, row, strict=True))
                key = _encode([values[k] for k in keys])
                if name == "tracked_picks" and "game_id" in values:
                    links[key] = (values["game_id"],)
                if name == "tracked_parlays" and "legs_json" in values:
                    legs = json.loads(values["legs_json"])
                    links[key] = tuple(leg.get("game_id") for leg in legs)
                    values["legs_json"] = [
                        {k: v for k, v in leg.items() if k not in LEG_MUTABLE} for leg in legs
                    ]
                key = _encode([values[k] for k in keys])
                if name == "prop_line_provenance":
                    links[key] = tuple(
                        values[c]
                        for c in (
                            "over_capture_id",
                            "over_selection_ordinal",
                            "under_capture_id",
                            "under_selection_ordinal",
                        )
                    )
                rows[key] = hashlib.sha256(
                    _encode([values[c] for c in columns]).encode()
                ).hexdigest()
            deletions = frozenset()
            if name == "tracked_parlays" and "grading_audit_log" in tables:
                deletions = frozenset(
                    _encode([r[0]])
                    for r in con.execute(
                        "SELECT entity_id FROM grading_audit_log WHERE entity_type='PARLAY' AND action='DELETE_PARLAY' AND actor_role='user'"
                    ).fetchall()
                )
            result[name] = TableBaseline(columns, keys, rows, links, deletions)
    return result


def validate(baseline, current):
    for name, before in baseline.items():
        if POLICIES[name].kind == "mutable":
            continue
        if name == "prop_line_provenance":
            after = current.get(name)
            old_quotes = baseline.get("prop_lines")
            new_quotes = current.get("prop_lines")
            for key, links in (before.links or {}).items():
                if not old_quotes or not new_quotes or key not in new_quotes.rows:
                    continue
                if old_quotes.rows.get(key) != new_quotes.rows[key]:
                    continue  # quote refreshed; provenance may legitimately change
                new_links = (after.links or {}).get(key) if after else None
                if new_links is None or any(
                    a is not None and b is None for a, b in zip(links, new_links, strict=True)
                ):
                    raise ValueError("Preservation violation: lost current provenance reference")
            continue
        after = current.get(name)
        if after is None:
            raise ValueError(f"Preservation violation: missing table {name}")
        for key, digest in before.rows.items():
            if key not in after.rows:
                if POLICIES[name].allow_delete and key in after.deletions - before.deletions:
                    continue
                raise ValueError(f"Preservation violation (truncamiento): lost key in {name}")
            if name in ("tracked_picks", "tracked_parlays") and key in (before.links or {}):
                for old, new in zip(before.links[key], after.links[key], strict=True):
                    old_id = str(old or "").strip()
                    new_id = str(new or "").strip()
                    synthetic = not old_id or old_id.lower().startswith("espn_")
                    if old_id != new_id and not (
                        synthetic and new_id and not new_id.lower().startswith("espn_")
                    ):
                        raise ValueError(f"Preservation violation: changed game reference in {name}")
            if after.rows[key] != digest:
                raise ValueError(f"Preservation violation: changed immutable content in {name}")


def protect_unreconciled_core(local_path: Path, remote_path: Path) -> None:
    """Core rows lack repo-scoped recovery metadata: keep the local file on divergence.

    Do not guess which mutable grade is newer or silently discard pending idempotency.
    An operator must reconcile/quarantine this copy before retrying initialization.
    """
    with (
        duckdb.connect(str(local_path), read_only=True) as local,
        duckdb.connect(str(remote_path), read_only=True) as remote,
    ):
        lt = {r[0] for r in local.execute("SHOW TABLES").fetchall()}
        rt = {r[0] for r in remote.execute("SHOW TABLES").fetchall()}
        for table in ("tracked_picks", "tracked_parlays", "grading_audit_log", "idempotency_keys"):
            if table not in lt:
                continue
            if table not in rt:
                if local.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]:
                    raise ValueError(f"Unreconciled local core: {table}; local file preserved")
                continue
            lc = {r[1] for r in local.execute(f"PRAGMA table_info('{table}')").fetchall()}
            rc = {r[1] for r in remote.execute(f"PRAGMA table_info('{table}')").fetchall()}
            cols = ",".join(f'"{c}"' for c in sorted(lc & rc))
            remote_rows = {
                _encode(r) for r in remote.execute(f'SELECT {cols} FROM "{table}"').fetchall()
            }
            if any(
                _encode(r) not in remote_rows
                for r in local.execute(f'SELECT {cols} FROM "{table}"').fetchall()
            ):
                raise ValueError(f"Unreconciled local core: {table}; local file preserved")


def validate_references(path: Path) -> None:
    """Required references and verified optional provenance must resolve in the snapshot."""
    checks = (
        ("odds_capture_availability", "odds_observations", "a.capture_id = b.capture_id", "TRUE"),
        ("injury_capture_availability", "injury_captures", "a.capture_id = b.capture_id", "TRUE"),
        ("injury_observations", "injury_captures", "a.capture_id = b.capture_id", "TRUE"),
        ("prediction_run_availability", "prediction_runs", "a.run_id = b.run_id", "TRUE"),
        ("prediction_snapshots", "prediction_runs", "a.run_id = b.run_id", "TRUE"),
        (
            "prediction_market_bindings",
            "prediction_snapshots",
            "a.prediction_id = b.prediction_id AND a.run_id = b.run_id",
            "TRUE",
        ),
        (
            "prediction_market_bindings",
            "odds_observations",
            "a.odds_capture_id = b.capture_id AND a.odds_selection_ordinal = b.selection_ordinal",
            "a.odds_provenance_status = 'verified_observation'",
        ),
        (
            "prop_line_provenance",
            "odds_observations",
            "a.over_capture_id = b.capture_id AND a.over_selection_ordinal = b.selection_ordinal",
            "a.over_capture_id IS NOT NULL",
        ),
        (
            "prop_line_provenance",
            "odds_observations",
            "a.under_capture_id = b.capture_id AND a.under_selection_ordinal = b.selection_ordinal",
            "a.under_capture_id IS NOT NULL",
        ),
    )
    with duckdb.connect(str(path), read_only=True) as con:
        tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        missing = POLICIES.keys() - tables
        if missing:
            raise ValueError(f"Missing tables required by preservation policy: {sorted(missing)}")
        for source, target, join, condition in checks:
            found = con.execute(
                f'SELECT 1 FROM "{source}" a WHERE ({condition}) AND NOT EXISTS (SELECT 1 FROM "{target}" b WHERE {join}) LIMIT 1'
            ).fetchone()
            if found:
                raise ValueError(f"Preservation violation: dangling reference {source} -> {target}")
