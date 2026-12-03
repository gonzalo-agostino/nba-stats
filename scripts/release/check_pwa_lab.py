"""Automated HTTPS lab smoke; does not certify physical installation."""
import json
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.release.pwa_lab import serve

lab = Path("reports/pwa-lab").resolve()
results = []
with tempfile.TemporaryDirectory() as directory:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(UTC)-timedelta(minutes=1))
            .not_valid_after(datetime.now(UTC)+timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_path = Path(directory) / "cert.pem"
    key_path = Path(directory) / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.create_default_context(cafile=str(cert_path))
    stop = threading.Event()
    worker = threading.Thread(target=serve, args=(lab, str(cert_path), str(key_path), "127.0.0.1", 8443, stop))
    worker.start()
    def request(path, data=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request("https://localhost:8443" + path, data=json.dumps(data).encode() if data is not None else None, headers=headers)
        try:
            with urllib.request.urlopen(req, context=context, timeout=3) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
    try:
        for _ in range(120):
            try:
                if request("/api/v1/auth/status")[0] == 200:
                    break
            except (OSError, TimeoutError):
                pass
            time.sleep(.25)
        code, data = request("/api/v1/auth/login", {"password": "synthetic-lab-only"})
        assert code == 200, (code, data)
        token = json.loads(data)["access_token"]
        for frontend, backend in (("old", "old"), ("old", "new"), ("new", "old"), ("new", "new")):
            (lab / "state.json").write_text(json.dumps({"frontend": frontend, "backend": backend, "save_mode": "normal"}))
            assert request("/")[0] == 200
            assert request("/manifest.webmanifest")[0] == 200
            assert request("/sw.js")[0] == 200
            code, status = request("/api/v1/auth/status", token=token)
            assert code == 200 and json.loads(status)["authenticated"]
            code, _ = request("/api/v1/props/build-parlay", {"target_odds": 3.5}, token)
            assert code == (409 if backend == "new" else 200), code
            assert request("/api/v1/props/build-parlay?client_contract=2", {"target_odds": 3.5}, token)[0] == 200
            results.append({"frontend": frontend, "backend": backend, "session": "passed", "contract": "passed"})
        (lab / "state.json").write_text(json.dumps({"frontend": "new", "backend": "new", "save_mode": "422"}))
        assert request("/api/v1/props/parlays", {}, token)[0] == 422
    finally:
        stop.set()
        worker.join(timeout=30)
        assert not worker.is_alive()
Path("reports/pwa-lab-smoke.json").write_text(json.dumps({"physical_installation": "pending", "https_proxy_matrix": results, "injected_422": "passed"}, indent=2))
print("HTTPS synthetic lab matrix passed; physical devices remain pending")
