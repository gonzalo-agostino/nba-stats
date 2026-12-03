"""Mixed synthetic history benchmark, real StorageManager and fake HF only."""
import argparse
import cProfile
import ctypes
import json
import os
import platform
import sys
import tempfile
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import duckdb

from nba_stats.data import storage
from nba_stats.data.preservation import CRITICAL_TABLES, capture, validate, validate_references

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.integral_fixture import REPO, build
from tests.test_storage_reliability import InMemoryFakeHFBackend, _make_settings


def rss_peak():
    if os.name != "nt":
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [(n, ctypes.c_size_t) for n in ("peak", "working", "pp", "p", "pn", "n", "page", "peakpage")]
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    ctypes.windll.kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    assert ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
    return counters.peak


class MeasuredLock:
    def __init__(self, lock):
        self.lock = lock
        self.local = threading.local()
        self.samples = []
    def __enter__(self):
        start = time.perf_counter()
        self.lock.acquire()
        acquired = time.perf_counter()
        stack = getattr(self.local, "stack", [])
        stack.append((start, acquired))
        self.local.stack = stack
        return self
    def __exit__(self, *args):
        start, acquired = self.local.stack.pop()
        self.samples.append({"thread": threading.current_thread().name, "wait_s": acquired-start, "held_s": time.perf_counter()-acquired})
        self.lock.release()


def run(rows, trace_allocations=True):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        seed = root / "seed.duckdb"
        build(seed)
        # One complete linked history bundle per capture/run, 96-feature JSON per prediction.
        # Equal table weights are an explicit scenario, not inferred production traffic.
        scalable = [t for t in CRITICAL_TABLES if t not in {"schema_migrations", "prop_line_provenance"}]
        bundles = max(1, rows // len(scalable))
        with duckdb.connect(str(seed)) as con:
            for table in scalable:
                info = con.execute(f"PRAGMA table_info('{table}')").fetchall()
                cols = []
                for _, col, dtype, _, _, pk in info:
                    if dtype == "UUID":
                        expr = "md5('synthetic-' || i)::UUID"
                    elif col == "features_json":
                        expr = "to_json(map_from_entries(list_transform(range(0,96), lambda x: struct_pack(key := 'synthetic_feature_' || x, value := ((i+x)%997)/13.0))))"
                    elif pk and dtype == "VARCHAR":
                        expr = f"'{table}-' || i"
                    elif col == "entity_id":
                        expr = "'tracked_picks-' || i"
                    else:
                        expr = f'base."{col}"'
                    cols.append(expr)
                keys = ",".join(f'"{r[1]}"' for r in info if r[5])
                con.execute(f'INSERT INTO "{table}" SELECT {",".join(cols)} FROM (SELECT * FROM "{table}" ORDER BY {keys} LIMIT 1) base CROSS JOIN range(3, ?) r(i)', [bundles+3])
            distribution = {t: con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in scalable}
        validate_references(seed)
        remote = InMemoryFakeHFBackend()
        remote.seed_from_db_path(seed)
        cfg = _make_settings(root / "writer", hf_dataset_repo=REPO, storage_sync_max_retries=0)
        lock = MeasuredLock(storage.STORAGE_WRITE_LOCK)
        if trace_allocations:
            tracemalloc.start()
        cpu = time.process_time()
        start = time.perf_counter()
        print(f"rows={rows} phase=baseline", file=sys.stderr, flush=True)
        baseline = capture(seed)
        baseline_s = time.perf_counter()-start
        profile = cProfile.Profile()
        print(f"rows={rows} phase=candidate", file=sys.stderr, flush=True)
        start = time.perf_counter()
        profile.enable()
        candidate = capture(seed, baseline)
        capture_s = time.perf_counter()-start
        start = time.perf_counter()
        validate(baseline, candidate)
        compare_s = time.perf_counter()-start
        profile.disable()
        del candidate, baseline
        stop = threading.Event()
        query_latencies = []
        def concurrent_probe():
            threading.current_thread().name = "concurrent-lock-probe"
            while not stop.wait(.05):
                query_start = time.perf_counter()
                with lock, duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
                    assert con.execute("SELECT status FROM tracked_picks WHERE pick_id='pick-1'").fetchone()
                query_latencies.append(time.perf_counter()-query_start)
        with patch.object(storage, "STORAGE_WRITE_LOCK", lock):
            mgr = storage.StorageManager(cfg, backend=remote)
            sync_lock = MeasuredLock(mgr._sync_lock)
            mgr._sync_lock = sync_lock
            start = time.perf_counter()
            print(f"rows={rows} phase=initialization", file=sys.stderr, flush=True)
            assert mgr.initialize_on_startup().ok
            initialization_s = time.perf_counter()-start
            pool = ThreadPoolExecutor(max_workers=1)
            probe = pool.submit(concurrent_probe)
            try:
                start = time.perf_counter()
                print(f"rows={rows} phase=snapshot", file=sys.stderr, flush=True)
                snap = storage.create_consistent_snapshot(cfg.duckdb_path, root)
                preparation_s = time.perf_counter()-start
                # Real change forces publication rather than SKIPPED_UNCHANGED.
                with lock, duckdb.connect(str(cfg.duckdb_path)) as con:
                    con.execute("INSERT INTO grading_audit_log (audit_id,entity_type,entity_id,action,actor_role,created_at) VALUES ('benchmark-new','PICK','pick-1','AUTO_GRADE','system',TIMESTAMP '2026-01-01')")
                mgr.mark_dirty("benchmark append", critical=True)
                start = time.perf_counter()
                print(f"rows={rows} phase=publication", file=sys.stderr, flush=True)
                result = mgr.sync_to_remote("mixed synthetic benchmark")
                publication_s = time.perf_counter()-start
                assert result.durable
            finally:
                stop.set()
                pool.shutdown(wait=True)
                probe.result()
        assert query_latencies, "No concurrent point query completed"
        python_peak = tracemalloc.get_traced_memory()[1] if trace_allocations else None
        if trace_allocations:
            tracemalloc.stop()
        prof = profile.getstats()
        def timing(fragment):
            return sum(e.inlinetime for e in prof if fragment in str(e.code))
        waits = [s["wait_s"] for s in lock.samples if s["thread"] == "concurrent-lock-probe"]
        return {"requested_rows": rows, "actual_history_rows": sum(distribution.values()), "distribution": distribution,
                "scenario": "equal linked table bundles; 96 varying numeric features (deterministic modulo-997 scenario); not measured production distribution",
                "platform": platform.platform(), "python": platform.python_version(), "logical_cpus": os.cpu_count(),
                "baseline_s": baseline_s, "candidate_capture_s": capture_s, "comparison_s": compare_s,
                "serialization_self_s": timing("_encode") + timing("encoder.py"), "hashing_self_s": timing("openssl_sha256") + timing("hexdigest"),
                "initialization_s": initialization_s, "snapshot_preparation_s": preparation_s,
                "snapshot_lock_and_wait_ms": snap.capture_duration_ms, "snapshot_file_hash_ms": snap.checksum_duration_ms,
                "publication_s": publication_s, "cpu_s": time.process_time()-cpu,
                "python_peak_bytes": python_peak, "tracemalloc_enabled": trace_allocations, "process_peak_rss_bytes": rss_peak(), "duckdb_bytes": seed.stat().st_size,
                "main_thread_locks": [s for s in lock.samples if s["thread"] == "MainThread"], "probe_samples": len(waits), "concurrent_probe_max_wait_s": max(waits, default=0),
                "sync_lock_samples": sync_lock.samples,
                "concurrent_query_count": len(query_latencies), "concurrent_query_max_s": max(query_latencies, default=0),
                "concurrent_query_p95_s": sorted(query_latencies)[int(.95*(len(query_latencies)-1))] if query_latencies else None,
                "limitations": "RSS includes native allocations, interpreter and fixture setup; Python and RSS peaks are not simultaneous; native allocation cannot be isolated by subtraction; fake HF has no external latency; concurrent point queries are not full HTTP endpoint throughput"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=10000)
    parser.add_argument("--no-tracemalloc", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    payload = json.dumps(run(args.rows, not args.no_tracemalloc))
    if args.output:
        args.output.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
