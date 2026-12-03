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


def run(rows):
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
                    elif pk and dtype == "VARCHAR":
                        expr = f"'{table}-' || i"
                    elif col == "entity_id":
                        expr = "'tracked_picks-' || i"
                    else:
                        expr = f'base."{col}"'
                    cols.append(expr)
                con.execute(f'INSERT INTO "{table}" SELECT {",".join(cols)} FROM (SELECT * FROM "{table}" LIMIT 1) base CROSS JOIN range(3, ?) r(i)', [bundles+3])
            distribution = {t: con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in scalable}
        validate_references(seed)
        remote = InMemoryFakeHFBackend()
        remote.seed_from_db_path(seed)
        cfg = _make_settings(root / "writer", hf_dataset_repo=REPO, storage_sync_max_retries=0)
        lock = MeasuredLock(storage.STORAGE_WRITE_LOCK)
        tracemalloc.start()
        cpu = time.process_time()
        start = time.perf_counter()
        baseline = capture(seed)
        baseline_s = time.perf_counter()-start
        profile = cProfile.Profile()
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
        def concurrent_probe():
            while not stop.wait(.01):
                with lock:
                    pass
        with patch.object(storage, "STORAGE_WRITE_LOCK", lock):
            mgr = storage.StorageManager(cfg, backend=remote)
            start = time.perf_counter()
            assert mgr.initialize_on_startup().ok
            initialization_s = time.perf_counter()-start
            probe = threading.Thread(target=concurrent_probe, name="concurrent-lock-probe")
            probe.start()
            try:
                start = time.perf_counter()
                snap = storage.create_consistent_snapshot(cfg.duckdb_path, root)
                preparation_s = time.perf_counter()-start
                # Real change forces publication rather than SKIPPED_UNCHANGED.
                with lock, duckdb.connect(str(cfg.duckdb_path)) as con:
                    con.execute("INSERT INTO grading_audit_log (audit_id,entity_type,entity_id,action,actor_role,created_at) VALUES ('benchmark-new','PICK','pick-1','AUTO_GRADE','system',TIMESTAMP '2026-01-01')")
                mgr.mark_dirty("benchmark append", critical=True)
                start = time.perf_counter()
                result = mgr.sync_to_remote("mixed synthetic benchmark")
                publication_s = time.perf_counter()-start
                assert result.durable
            finally:
                stop.set()
                probe.join()
        python_peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        prof = profile.getstats()
        def timing(fragment):
            return sum(e.inlinetime for e in prof if fragment in str(e.code))
        waits = [s["wait_s"] for s in lock.samples if s["thread"] == "concurrent-lock-probe"]
        return {"requested_rows": rows, "actual_history_rows": sum(distribution.values()), "distribution": distribution,
                "scenario": "equal complete linked table bundles; 96 numeric features per snapshot; not measured production distribution",
                "platform": platform.platform(), "python": platform.python_version(), "logical_cpus": os.cpu_count(),
                "baseline_s": baseline_s, "candidate_capture_s": capture_s, "comparison_s": compare_s,
                "serialization_self_s": timing("_encode") + timing("encoder.py"), "hashing_self_s": timing("openssl_sha256") + timing("hexdigest"),
                "initialization_s": initialization_s, "snapshot_preparation_s": preparation_s,
                "snapshot_lock_and_wait_ms": snap.capture_duration_ms, "snapshot_file_hash_ms": snap.checksum_duration_ms,
                "publication_s": publication_s, "cpu_s": time.process_time()-cpu,
                "python_peak_bytes": python_peak, "process_peak_rss_bytes": rss_peak(), "duckdb_bytes": seed.stat().st_size,
                "main_thread_locks": [s for s in lock.samples if s["thread"] == "MainThread"], "probe_samples": len(waits), "concurrent_probe_max_wait_s": max(waits, default=0),
                "limitations": "RSS includes native allocations, interpreter and fixture setup; Python and RSS peaks are not simultaneous; native allocation cannot be isolated by subtraction; fake HF has no external latency; probe measures lock admission, not endpoint throughput"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=10000)
    args = parser.parse_args()
    print(json.dumps(run(args.rows)))
