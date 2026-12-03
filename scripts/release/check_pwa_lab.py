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
from playwright.sync_api import expect, sync_playwright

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
        # Exercise the actual PWA, in addition to the narrower component harness.
        # Certificate trust on physical devices remains a manual requirement.
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--ignore-certificate-errors"])
            page = browser.new_page(ignore_https_errors=True)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("https://localhost:8443")
            expect(page.locator("body")).to_contain_text("Jugador", timeout=30000)
            page.get_by_role("button", name="Iniciar sesión", exact=True).first.click()
            page.locator('input[type="password"]').fill("synthetic-lab-only")
            page.get_by_role("button", name="Desbloquear", exact=True).click()
            expect(page.get_by_role("button", name="Sesión activa", exact=True).first).to_be_visible()
            page.reload()
            expect(page.get_by_role("button", name="Sesión activa", exact=True).first).to_be_visible()
            expect(page.locator("body")).to_contain_text("Jugador")
            save_keys = []
            page.on("request", lambda request: save_keys.append(request.headers.get("idempotency-key"))
                    if request.method == "POST" and "/api/v1/props/parlays" in request.url else None)
            page.get_by_role("button", name="Combinada", exact=True).first.click()
            save = page.get_by_role("button", name="Guardar en Historial")
            expect(save).to_be_enabled()
            save.click()
            expect(page.get_by_text("Synthetic lab: game started", exact=False)).to_be_visible()
            expect(save).to_be_enabled()
            save.click()
            expect(save).to_be_enabled()
            assert len(save_keys) == 2 and save_keys[0] and save_keys[0] == save_keys[1]
            expect(page.get_by_text("Combinada guardada en tu historial", exact=False)).to_have_count(0)
            page.wait_for_timeout(1000)
            assert not errors, errors
            page.screenshot(path="reports/pwa-lab-smoke-ui.png", full_page=True)
            browser.close()
    finally:
        stop.set()
        worker.join(timeout=30)
        assert not worker.is_alive()
Path("reports/pwa-lab-smoke.json").write_text(json.dumps({"physical_installation": "pending", "https_proxy_matrix": results, "injected_422": "passed", "full_pwa_render_login_reload": "passed", "full_pwa_422_retry_no_false_success": "passed"}, indent=2))
print("HTTPS synthetic lab matrix passed; physical devices remain pending")
