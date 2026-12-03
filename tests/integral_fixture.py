"""Deterministic synthetic warehouse for release evidence; no provider calls."""
import hashlib
import json
import uuid
from datetime import UTC, date, datetime
from unittest.mock import patch

import duckdb

from nba_stats.data import migrations
from nba_stats.data.schema import DDL_STATEMENTS

REPO = "synthetic/integral"
STAMP = datetime(2026, 1, 1, 12, tzinfo=UTC)


def create_schema(con, version=7):
    # Construct legacy schemas forward, using actual migration functions (no DROP).
    for ddl in DDL_STATEMENTS:
        if any(f"EXISTS {t} (" in ddl for t in ("grading_audit_log", "idempotency_keys")):
            continue
        if "EXISTS tracked_picks (" in ddl:
            ddl = ddl.replace("graded_at TIMESTAMP,", "graded_at TIMESTAMP")
            ddl = ddl.replace("        grading_method VARCHAR,\n", "")
            ddl = ddl.replace("        odds_source VARCHAR DEFAULT 'UNKNOWN'\n", "")
        con.execute(ddl)
    with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:version]):
        migrations.run_migrations(con)


def row_values(info, n, *, sparse=False):
    uid = str(uuid.UUID(int=n))
    features = {f"synthetic_feature_{i}": round((n + i) / 13, 6) for i in range(96)}
    special = {
        "storage_repo": REPO, "game_id": f"game-{n}", "event_id": f"event-{n}",
        "player_id": n, "nba_player_id": n, "team_id": n,
        "home_team_id": 1, "away_team_id": 2, "opponent_team_id": 3-n,
        "opp_team_id": 3-n, "player_name": f"Synthetic Player {n}",
        "player_name_norm": f"synthetic player {n}", "full_name": f"Synthetic {n}",
        "game_date": date(2026, 1, n), "season": "2025-26", "season_type": "Regular Season",
        "bookmaker": "synthetic", "stat": "pts", "market": "player_points",
        "side": "OVER", "identity_status": "resolved", "selection_type": "PICK",
        "status": "PENDING", "raw_status": "Questionable", "completeness": "complete",
        "injury_provenance_status": "verified_capture",
        "odds_provenance_status": "verified_observation", "line": 21.5,
        "decimal_price": 1.91, "over_odds": 1.91, "under_odds": 1.95,
        "odds_decimal": 1.91, "projected_value": 24.5, "projected_minutes": 32.,
        "odds_source": "BOOKMAKER", "grading_method": None, "actual_value": None,
        "profit_units": None, "graded_at": None, "observation_count": 1, "team_count": 1,
        "malformed_entry_count": 0, "error_message": None, "selection_ordinal": n,
        "observation_ordinal": n, "snapshot_ordinal": n, "odds_selection_ordinal": n,
        "injury_observation_ordinal": n, "over_selection_ordinal": n,
        "under_selection_ordinal": 2 if n == 1 else n, "request_hash": hashlib.sha256(f"request-{n}".encode()).hexdigest(),
        "model_artifact_sha256": hashlib.sha256(b"synthetic-model").hexdigest(),
        "status_code": 200, "endpoint": "/api/v1/props/parlays", "actor_role": "system",
        "action": "AUTO_GRADE", "entity_type": "PICK", "entity_id": f"pick-{n}",
        "pick_id": f"pick-{n}", "parlay_id": f"parlay-{n}", "legs_total": 1,
        "legs_won": 0, "legs_lost": 0, "legs_void": 0, "combined_odds": 1.91,
        "stake_units": 1., "estimated_prob": None, "effective_odds": None,
        "features_json": json.dumps(features, sort_keys=True),
        "intermediate_json": '{"minutes":32,"rate":0.765625}',
        "config_json": '{"synthetic":true,"feature_count":96}',
        "injury_context_json": '{"status":"DTD","absence_semantics":"unknown_not_available"}',
        "missing_reasons_json": '[]', "response_json": json.dumps({"parlay_id":f"parlay-{n}"}),
        "legs_json": json.dumps([{"pick_id":f"pick-{n}", "game_id":f"game-{n}",
                                  "line":21.5,"side":"OVER","odds_decimal":1.91,
                                  "status":"PENDING","actual_value":None}]),
        "operation": "save_parlay", "selection_key": f"pick-{n}",
        "exclusion_reason": "started", "schedule_source": "synthetic",
        "game_state_category": "started",
    }
    result = []
    # Optional references must be absent together, never fabricated from matching values.
    nullable_links = {"injury_capture_id", "injury_observation_ordinal", "odds_capture_id",
                      "odds_selection_ordinal", "over_capture_id", "over_selection_ordinal",
                      "under_capture_id", "under_selection_ordinal"}
    for _, col, dtype, required, _, pk in info:
        value = (uid if dtype == "UUID" else STAMP if "TIMESTAMP" in dtype
                 else date(2026, 1, n) if dtype == "DATE" else n if "INT" in dtype
                 else float(n) if dtype in {"DOUBLE", "FLOAT"} else True if dtype == "BOOLEAN"
                 else f"synthetic-{n}")
        value = special.get(col, value)
        if sparse and not required and not pk:
            value = None
        if sparse and col in nullable_links:
            value = None
        if sparse and col in {"injury_provenance_status", "odds_provenance_status"}:
            value = "missing_reference"
        result.append(value)
    return result


def populate(con):
    for (table,) in con.execute("SHOW TABLES").fetchall():
        if table == "schema_migrations":
            continue
        info = con.execute(f"PRAGMA table_info('{table}')").fetchall()
        for n in (1, 2):
            values = row_values(info, n, sparse=n == 2)
            if table == "injury_observations":
                values[[r[1] for r in info].index("status")] = "DTD" if n == 1 else None
            if table == "grading_audit_log":
                updates = ({"entity_type": "PICK", "entity_id": "pick-1",
                            "action": "MANUAL_GRADE", "actor_role": "user",
                            "prev_status": "PENDING", "new_status": "WIN",
                            "prev_actual_value": None, "new_actual_value": 30.,
                            "prev_profit_units": None, "new_profit_units": .91,
                            "prev_grading_method": None, "new_grading_method": "MANUAL"}
                           if n == 1 else {"action": "CREATE_PICK", "entity_id": "pick-2"})
                values = [updates.get(r[1], v) for r, v in zip(info, values, strict=True)]
            if n == 1 and table in {"tracked_picks", "tracked_parlays"}:
                updates = {"status": "WIN", "actual_value": 30., "profit_units": .91,
                           "grading_method": "MANUAL", "graded_at": STAMP,
                           "effective_odds": 1.91, "legs_won": 1,
                           "estimated_prob": .5}
                if table == "tracked_parlays":
                    legs = json.loads(values[[r[1] for r in info].index("legs_json")])
                    legs[0].update(status="WIN", actual_value=30.)
                    updates["legs_json"] = json.dumps(legs)
                values = [updates.get(r[1], v) for r, v in zip(info, values, strict=True)]
            con.execute(f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in values)})', values)
        if table == "injury_captures":
            values = row_values(info, 3)
            updates = {"completeness": "provider_error", "observation_count": 0,
                       "team_count": 0, "error_message": "Synthetic provider failure"}
            values = [updates.get(r[1], v) for r, v in zip(info, values, strict=True)]
            con.execute(f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in values)})', values)
        if table == "odds_observations":
            values = row_values(info, 1)
            updates = {"side": "UNDER", "selection_ordinal": 2, "decimal_price": 1.95}
            values = [updates.get(r[1], v) for r, v in zip(info, values, strict=True)]
            con.execute(f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in values)})', values)


def build(path, version=7):
    with duckdb.connect(str(path)) as con:
        create_schema(con, version)
        populate(con)


def contents(path):
    """Full keyed column values, with deterministic serialization and per-row digests."""
    result = {}
    with duckdb.connect(str(path), read_only=True) as con:
        for (table,) in con.execute("SHOW TABLES").fetchall():
            info = con.execute(f"PRAGMA table_info('{table}')").fetchall()
            columns = [r[1] for r in info]
            keys = [r[1] for r in info if r[5]]
            rows = {}
            for row in con.execute(f'SELECT * FROM "{table}"').fetchall():
                data = dict(zip(columns, row, strict=True))
                key = json.dumps([data[k] for k in keys], default=str)
                encoded = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
                rows[key] = {"values": data, "sha256": hashlib.sha256(encoded.encode()).hexdigest()}
            result[table] = rows
    return result
