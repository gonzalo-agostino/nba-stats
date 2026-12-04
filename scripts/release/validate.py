"""Offline release gate. Uses versioned synthetic fixtures and fake HF only."""

import os
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[2]
os.chdir(root)
os.environ.update(
    APP_ENV="test", HF_DATASET_REPO="", HF_TOKEN="", THE_ODDS_API_KEY="", AUTO_SYNC_ENABLED="false"
)
out = Path(sys.argv[1] if len(sys.argv) > 1 else "release-evidence")
out.mkdir(parents=True, exist_ok=True)
commands = [
    [sys.executable, "-m", "pytest", "-v", "--cov", "--cov-report=json", "--cov-report=xml", "--junitxml=" + str(out / "regressions.xml")],
    [
        sys.executable,
        "-m",
        "pytest",
        "-v",
        "scripts/release/test_recovery.py",
        "--confcutdir=.",
        "-p", "tests.conftest",
        "--junitxml=" + str(out / "recovery.xml"),
    ],
]
commands.append([sys.executable, "scripts/check_coverage.py"])
failed = False
for i, command in enumerate(commands):
    with (out / f"run-{i}.log").open("w", encoding="utf-8") as log:
        result = subprocess.run(command, check=False, stdout=log, stderr=subprocess.STDOUT)
    print(f"{command}: exit={result.returncode}", flush=True)
    failed |= result.returncode != 0
sys.exit(int(failed))
