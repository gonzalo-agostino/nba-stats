"""HTTPS LAN lab: isolated synthetic APIs, selectable actual frontend builds."""
import argparse
import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import tarfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.check_browser_contract import BASELINE
from tests.integral_fixture import build


def prepare(lab):
    lab.mkdir(parents=True, exist_ok=True)
    old = lab / "old-source"
    old.mkdir(exist_ok=True)
    archive = lab / "old-source.tar"
    subprocess.run(["git", "archive", "-o", str(archive), BASELINE, "src", "frontend"], cwd=ROOT, check=True)
    with tarfile.open(archive) as source:
        source.extractall(old, filter="data")
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    new = lab / "new-source"
    shutil.copytree(ROOT / "frontend", new / "frontend", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("node_modules", "dist"))
    for label, source in (("old", old), ("new", new)):
        env = dict(os.environ, VITE_API_BASE_URL="")
        subprocess.run([npm, "ci"], cwd=source / "frontend", env=env, check=True)
        subprocess.run([npm, "run", "build", "--", "--outDir", str(lab / (label + "-dist"))], cwd=source / "frontend", env=env, check=True)
        api_root = lab / (label + "-api") / "data" / "warehouse"
        api_root.mkdir(parents=True, exist_ok=True)
        db = api_root / "nba.duckdb"
        if not db.exists():
            build(db)
    (lab / "state.json").write_text(json.dumps({"frontend": "old", "backend": "old", "save_mode": "normal"}))


def serve(lab, cert, key, bind, port, stop=None):
    class Handler(SimpleHTTPRequestHandler):
        def state(self):
            state = json.loads((lab / "state.json").read_text())
            assert state["frontend"] in {"old", "new"} and state["backend"] in {"old", "new"}
            return state
        def translate_path(self, path):
            self.directory = str(lab / (self.state()["frontend"] + "-dist"))
            return super().translate_path(path)
        def end_headers(self):
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'")
            super().end_headers()
        def proxy(self):
            state = self.state()
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.command == "POST" and self.path.split("?")[0] == "/api/v1/props/parlays" and state["save_mode"] == "422":
                payload = json.dumps({"detail": {"code": "PREGAME_ELIGIBILITY_VIOLATION", "message": "Synthetic lab: game started"}}).encode()
                self.send_response(422)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            connection = http.client.HTTPConnection("127.0.0.1", 4192 if state["backend"] == "old" else 4193, timeout=15)
            try:
                connection.request(self.command, self.path, body=body, headers={k: v for k, v in self.headers.items() if k.lower() not in {"host", "connection", "accept-encoding"}})
                response = connection.getresponse()
                data = response.read()
                self.send_response(response.status)
                self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                connection.close()
        def do_GET(self):
            if self.path.startswith("/api/"):
                self.proxy()
            else:
                super().do_GET()
        def do_POST(self):
            self.proxy() if self.path.startswith("/api/") else self.send_error(404)

    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "HOME"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    children = []
    try:
        for label, source, api_port in (("old", lab / "old-source", 4192), ("new", ROOT, 4193)):
            children.append(subprocess.Popen([sys.executable, str(ROOT / "scripts/check_browser_contract.py"), str(source), str(api_port), "--manual"], cwd=lab / (label + "-api"), env=env))
        with ThreadingHTTPServer((bind, port), Handler) as server:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            print(f"Synthetic HTTPS lab on {bind}:{port}. Switch state.json; Ctrl+C stops all APIs.", flush=True)
            if stop is None:
                server.serve_forever()
            else:
                server.timeout = .2
                while not stop.is_set():
                    server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        for child in children:
            child.terminate()
        for child in children:
            child.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "serve"])
    parser.add_argument("--lab", type=Path, default=ROOT / "reports/pwa-lab")
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.lab.resolve())
    else:
        if not args.cert or not args.key:
            parser.error("serve requires --cert and --key from an isolated trusted local CA")
        serve(args.lab.resolve(), args.cert, args.key, args.bind, args.port)
