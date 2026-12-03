"""Verify two independent clean builds; never label a rebuild as rollback."""
import json
import re
import subprocess
import time
from pathlib import Path


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True)


out = Path("release-evidence")
expected = json.loads(Path("scripts/release/build-constraints.json").read_text())
inventories = []
for tag in ("validation", "rebuilt"):
    image = "nba-release:" + tag
    log = docker("run", "--rm", "--network", "none", image, "cat", "/home/user/build-resolution.log")
    (out / f"build-resolution-{tag}.log").write_text(log)
    build = {}
    for item in expected:
        name, version = item["requirement"].split("==")
        assert re.search(re.escape(name) + "==" + re.escape(version), log), item
        build[name] = version
    runtime = json.loads(docker("run", "--rm", "--network", "none", "-e", "APP_ENV=test", image,
        "python", "-c", "import os,json,importlib.metadata as m; from pathlib import Path; import lightgbm,duckdb,nba_stats.api.app; assert os.getuid()==1000; [p.touch() for p in [Path('data/warehouse/probe'),Path('artifacts/models/probe')]]; print(json.dumps({d.metadata['Name']:d.version for d in m.distributions()},sort_keys=True))"))
    system = docker("run", "--rm", "--network", "none", image, "dpkg-query", "-W")
    inventory = {"runtime": runtime, "build": build, "system": system}
    (out / f"inventories-{tag}.json").write_text(json.dumps(inventory, indent=2))
    inventories.append(inventory)
    name = "clean-smoke-" + tag
    docker("run", "-d", "--name", name, "--network", "none", "-e", "APP_ENV=test", "-e", "AUTO_SYNC_ENABLED=false", image)
    try:
        for attempt in range(40):
            result = subprocess.run(["docker", "exec", name, "python", "-c", "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:8080/api/v1/health').status==200"], capture_output=True, check=False)
            if result.returncode == 0:
                break
            time.sleep(1)
        assert result.returncode == 0
    finally:
        (out / f"startup-{tag}.log").write_text(docker("logs", name))
        docker("stop", name)
assert inventories[0] == inventories[1], "Clean dependency inventories differ"
first = json.loads((out / "build.json").read_text())
second = json.loads((out / "rebuilt-build.json").read_text())
assert first["buildx.build.provenance"]["materials"] == second["buildx.build.provenance"]["materials"]
(out / "clean-build-comparison.json").write_text(json.dumps({
    "inventories_equal": True, "base_materials_equal": True,
    "first_digest": first["containerimage.digest"], "second_digest": second["containerimage.digest"],
    "digests_equal": first["containerimage.digest"] == second["containerimage.digest"],
    "interpretation": "Clean rebuild, not a second operational rollback binary. Timestamps and layer metadata may differ; no bitwise reproducibility claim.",
}, indent=2))
