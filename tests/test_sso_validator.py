"""http_sso_validator against a real local HTTP server (task 3.1; Req 4.2, 10.3, 10.5)."""
import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from oauth import identity  # noqa: E402

SECRET = "s3cret-app-credential"
TOKEN = "login-ticket-123"
USER = {"sub": "u_123", "email": "a@b.c", "amr": ["pwd", "mfa"]}


@pytest.fixture
def provider():
    state = {"reply": (200, json.dumps({"valid": True, "user": USER}).encode()), "seen": []}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            state["seen"].append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(n))))
            code, body = state["reply"]
            self.send_response(code)
            if code in (301, 302):
                self.send_header("Location", "http://127.0.0.1:1/x")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{srv.server_port}"
    yield state
    srv.shutdown()


def test_sends_bearer_and_app_id_and_returns_full_user(provider):
    v = identity.http_sso_validator(provider["url"], "haccp", SECRET)
    assert v(TOKEN) == USER
    assert provider["seen"] == [("/sso/validate", f"Bearer {SECRET}", {"token": TOKEN, "app_id": "haccp"})]


@pytest.mark.parametrize("reply", [
    (200, b'{"valid": false}'),
    (200, b"not json"),
    (200, json.dumps({"valid": True, "user": {"email": "a@b.c"}}).encode()),
    (200, json.dumps({"valid": True, "user": {"sub": ""}}).encode()),
    (200, json.dumps({"valid": True}).encode()),
    (500, b"{}"),
    (302, b""),
])
def test_failures_return_none(provider, reply):
    provider["reply"] = reply
    assert identity.http_sso_validator(provider["url"], "haccp", SECRET)(TOKEN) is None


def test_unreachable_provider_returns_none_and_logs_no_secret(caplog):
    v = identity.http_sso_validator("http://127.0.0.1:1", "haccp", SECRET, timeout=1)
    with caplog.at_level(logging.DEBUG):
        assert v(TOKEN) is None
    assert SECRET not in caplog.text and TOKEN not in caplog.text


def test_non_https_remote_url_rejected():
    with pytest.raises(ValueError):
        identity.http_sso_validator("http://example.com", "haccp", SECRET)
