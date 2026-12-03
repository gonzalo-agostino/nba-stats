"""Synthetic preservation CPU/memory benchmark; no remote calls or real databases."""

import argparse
import json
import shutil
import tempfile
import time
import tracemalloc
from pathlib import Path

import duckdb

from nba_stats.data.preservation import capture, validate
from nba_stats.data.schema import init_schema

parser = argparse.ArgumentParser()
parser.add_argument("--rows", type=int, default=10000)
args = parser.parse_args()
with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "synthetic.duckdb"
    with duckdb.connect(str(path)) as con:
        init_schema(con)
        con.execute(
            f"INSERT INTO grading_audit_log (audit_id, entity_type, entity_id, action, actor_role, created_at) SELECT 'audit-' || i, 'PICK', 'synthetic', 'AUTO_GRADE', 'system', TIMESTAMP '2026-01-01' FROM range({args.rows}) t(i)"
        )
    # The scaling workload remains audit-only; do not claim representative distribution.
    tracemalloc.start()
    cpu = time.process_time()
    copy_start = time.perf_counter()
    shutil.copy2(path, path.with_suffix(".snapshot"))
    copy_seconds = time.perf_counter() - copy_start
    start = time.perf_counter()
    baseline = capture(path)
    baseline_seconds = time.perf_counter() - start
    candidate_start = time.perf_counter()
    candidate = capture(path, baseline)
    validate(baseline, candidate)
    print(
        json.dumps(
            {
                "rows": args.rows,
                "baseline_seconds": baseline_seconds,
                "comparison_capture_seconds": time.perf_counter() - candidate_start,
                "copy_seconds": copy_seconds,
                "cpu_seconds": time.process_time() - cpu,
                "duckdb_bytes": path.stat().st_size,
                "rss_peak_bytes": None,
                "limitations": "audit scaling only; RSS, locks, remote latency and representative mix unmeasured",
                "two_captures_and_compare_seconds": round(time.perf_counter() - start, 4),
                "python_peak_bytes": tracemalloc.get_traced_memory()[1],
            }
        )
    )
