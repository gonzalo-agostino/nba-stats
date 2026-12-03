"""Synthetic preservation CPU/memory benchmark; no remote calls or real databases."""

import json
import tempfile
import time
import tracemalloc
from pathlib import Path

import duckdb

from nba_stats.data.preservation import capture, validate
from nba_stats.data.schema import init_schema

with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "synthetic.duckdb"
    with duckdb.connect(str(path)) as con:
        init_schema(con)
        con.execute(
            "INSERT INTO grading_audit_log (audit_id, entity_type, entity_id, action, actor_role, created_at) SELECT 'audit-' || i, 'PICK', 'synthetic', 'AUTO_GRADE', 'system', TIMESTAMP '2026-01-01' FROM range(10000) t(i)"
        )
    tracemalloc.start()
    start = time.perf_counter()
    baseline = capture(path)
    candidate = capture(path, baseline)
    validate(baseline, candidate)
    print(
        json.dumps(
            {
                "rows": 10000,
                "two_captures_and_compare_seconds": round(time.perf_counter() - start, 4),
                "python_peak_bytes": tracemalloc.get_traced_memory()[1],
            }
        )
    )
