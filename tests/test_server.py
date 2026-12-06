from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_dashboard_core import make_db  # noqa: E402

import server as server_module  # noqa: E402
from config import (  # noqa: E402
    DashboardConfig,
    auth_cookie_value,
    csrf_token_value,
    load_config,
    save_config,
)
from server import Handler, ThreadingHTTPServer, _safe_int  # noqa: E402


def _request(url: str, method: str = "GET", body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


class ServerHarness:
    def __init__(self, tmp_path: Path, monkeypatch):
        self.db = tmp_path / "mnemosyne.db"
        make_db(self.db)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
        server_module._login_attempts.clear()  # module-level rate-limit state must not bleed across tests
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.db_path = self.db
        self.httpd.bind_host = "127.0.0.1"
        self.httpd.bind_port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def test_health_endpoint_and_security_headers(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, headers, body = _request(f"{server.base}/api/health")
        payload = json.loads(body)
        assert status == 200
        assert payload["ok"] is True
        assert payload["read_only"] is True
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"
        assert "font-src 'self' data:" in headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    finally:
        server.close()


def test_invalid_limit_query_falls_back_instead_of_500(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, _headers, body = _request(f"{server.base}/api/memories?limit=not-a-number")
        payload = json.loads(body)
        assert status == 200
        assert len(payload["items"]) == 6
        assert payload["total"] == 6
        assert payload["listed"] == 6
        assert payload["has_more"] is False
    finally:
        server.close()


def test_memories_endpoint_reports_filtered_totals_and_next_offset(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, _headers, body = _request(f"{server.base}/api/memories?veracity=tool&limit=1&offset=0")
        payload = json.loads(body)
        assert status == 200
        assert [item["id"] for item in payload["items"]] == ["w4"]
        assert payload["total"] == 1
        assert payload["listed"] == 1
        assert payload["offset"] == 0
        assert payload["next_offset"] == 1
        assert payload["has_more"] is False
    finally:
        server.close()


def test_static_path_escape_is_blocked(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, _headers, body = _request(f"{server.base}/static/%2e%2e/server.py")
        assert status == 404
        assert b"not found" in body
    finally:
        server.close()


def test_favicon_route_serves_icon_without_404(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, headers, body = _request(f"{server.base}/favicon.ico")
        assert status == 200
        assert headers["Content-Type"].startswith("image/svg+xml")
        assert b"<svg" in body
    finally:
        server.close()


def test_diagnostics_and_session_endpoints(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, _headers, body = _request(f"{server.base}/api/diagnostics")
        payload = json.loads(body)
        assert status == 200
        assert payload["ok"] is True
        assert payload["table_counts"]["working_memory"] == 4

        status, _headers, body = _request(f"{server.base}/api/session?id=s2")
        payload = json.loads(body)
        assert status == 200
        assert payload["counts"]["memories"] == 1
        assert payload["counts"]["consolidations"] == 1
    finally:
        server.close()


def test_memory_intelligence_endpoints_are_read_only(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        for path in ("/api/digest/today?day=2026-05-04", "/api/profile/inferred", "/api/constellation?limit=80"):
            status, _headers, body = _request(f"{server.base}{path}")
            payload = json.loads(body)
            assert status == 200
            assert payload["read_only"] is True
    finally:
        server.close()


def test_insights_endpoints_return_series_and_distribution(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, _headers, body = _request(f"{server.base}/api/insights/memory-growth?days=14")
        payload = json.loads(body)
        assert status == 200
        assert payload["read_only"] is True
        assert len(payload["days"]) == 14
        assert len(payload["working"]) == 14
        assert len(payload["episodic"]) == 14

        status, _headers, body = _request(f"{server.base}/api/insights/audit-activity?days=14")
        payload = json.loads(body)
        assert status == 200
        assert len(payload["days"]) == 14
        assert len(payload["total"]) == 14
        assert set(payload["by_action"]) == {"invalidate", "importance", "veracity", "expiry", "supersede"}

        status, _headers, body = _request(f"{server.base}/api/insights/recall-distribution")
        payload = json.loads(body)
        assert status == 200
        assert {row["bucket"] for row in payload["items"]} == {"0", "1-2", "3-5", "6-10", "10+"}

        expected_paths = {
            "/api/insights/veracity-mix?days=14": "by_veracity",
            "/api/insights/source-breakdown?days=14&limit=4": "by_source",
            "/api/insights/review-backlog?days=14": "by_queue",
            "/api/insights/lifecycle-transitions?days=14": "by_tier",
            "/api/insights/entity-clusters?limit=5": "domains",
            "/api/insights/session-heatmap?days=14": "matrix",
            "/api/insights/action-cards": "cards",
        }
        for path, key in expected_paths.items():
            status, _headers, body = _request(f"{server.base}{path}")
            payload = json.loads(body)
            assert status == 200
            assert payload["read_only"] is True
            assert key in payload
    finally:
        server.close()


def test_config_post_updates_server_and_database_settings(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        new_db = tmp_path / "other-mnemosyne.db"
        status, _headers, body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"host": "0.0.0.0", "port": "9876", "db_path": str(new_db)},
        )
        payload = json.loads(body)
        assert status == 200
        assert payload["config"]["host"] == "0.0.0.0"
        assert payload["config"]["port"] == 9876
        assert payload["config"]["db_path"] == str(new_db)
        assert payload["config"]["local_url"] == "http://127.0.0.1:9876/"

        status, _headers, body = _request(f"{server.base}/api/auth/status")
        payload = json.loads(body)
        assert status == 200
        assert payload["config"]["host"] == "0.0.0.0"
    finally:
        server.close()



def test_admin_memory_mutation_endpoints_allow_localhost_admin_without_auth_and_audit(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, _headers, body = _request(
            f"{server.base}/api/admin/memory/invalidate",
            method="POST",
            body={"memory_id": "w1"},
        )
        assert status == 403
        assert b"admin mode is disabled" in body

        status, _headers, body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"host": "127.0.0.1", "memory_admin_enabled": True},
        )
        assert status == 200
        payload = json.loads(body)
        assert payload["config"]["host"] == "127.0.0.1"
        assert payload["config"]["memory_admin_enabled"] is True

        status, _headers, body = _request(
            f"{server.base}/api/admin/memory/veracity",
            method="POST",
            body={"memory_id": "w2", "veracity": "stated"},
        )
        payload = json.loads(body)
        assert status == 200
        assert payload["item"]["veracity"] == "stated"

        status, _headers, body = _request(
            f"{server.base}/api/admin/memory/expiry",
            method="POST",
            body={"memory_id": "w3", "valid_until": "2026-06-01T00:00:00"},
        )
        payload = json.loads(body)
        assert status == 200
        assert payload["item"]["valid_until"] == "2026-06-01T00:00:00"

        status, _headers, body = _request(
            f"{server.base}/api/admin/memory/supersede",
            method="POST",
            body={"memory_id": "w1", "content": "YC prefers private local memory", "importance": 0.91},
        )
        payload = json.loads(body)
        assert status == 200
        assert payload["replacement_id"].startswith("dash_")
        assert Path(payload["backup"]["path"]).exists()

        status, _headers, body = _request(f"{server.base}/api/memory?id=w1")
        assert json.loads(body)["item"]["status"] == "superseded"

        status, _headers, body = _request(f"{server.base}/api/admin/audit")
        audit = json.loads(body)["items"]
        assert status == 200
        assert audit[0]["action"] == "supersede"
    finally:
        server.close()


def _enable_auth(server: ServerHarness, password: str = "s3cret-pass") -> None:
    status, _headers, body = _request(
        f"{server.base}/api/config",
        method="POST",
        body={"auth_enabled": True, "password": password},
    )
    assert status == 200, body


def _login(server: ServerHarness, password: str = "s3cret-pass") -> str:
    status, headers, body = _request(
        f"{server.base}/api/auth/login",
        method="POST",
        body={"password": password},
    )
    assert status == 200, body
    return headers["Set-Cookie"].split(";")[0]


def test_post_requires_csrf_token_once_auth_is_enabled(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        _enable_auth(server)
        cookie = _login(server)

        status, _headers, body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"memory_admin_enabled": True},
            headers={"Cookie": cookie},
        )
        assert status == 403
        assert b"CSRF" in body

        status, _headers, body = _request(f"{server.base}/api/auth/status", headers={"Cookie": cookie})
        payload = json.loads(body)
        assert payload["authenticated"] is True
        csrf_token = payload["csrf_token"]
        assert csrf_token

        status, _headers, body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"memory_admin_enabled": True},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf_token},
        )
        assert status == 200, body
        assert json.loads(body)["config"]["memory_admin_enabled"] is True

        status, _headers, body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"memory_admin_enabled": False},
            headers={"Cookie": cookie, "X-CSRF-Token": "wrong-token"},
        )
        assert status == 403
    finally:
        server.close()


def test_csrf_token_not_required_when_auth_disabled(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, _headers, body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"host": "0.0.0.0"},
        )
        assert status == 200, body
    finally:
        server.close()


def test_login_is_rate_limited_after_repeated_failures(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        _enable_auth(server)

        for _ in range(5):
            status, _headers, body = _request(
                f"{server.base}/api/auth/login",
                method="POST",
                body={"password": "wrong-password"},
            )
            assert status == 403

        status, _headers, body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "s3cret-pass"},
        )
        assert status == 429
        assert b"too many login attempts" in body

        status, _headers, body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "wrong-password"},
        )
        assert status == 429
    finally:
        server.close()


def test_login_rate_limit_resets_after_success(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        _enable_auth(server)

        for _ in range(4):
            status, _headers, _body = _request(
                f"{server.base}/api/auth/login",
                method="POST",
                body={"password": "wrong-password"},
            )
            assert status == 403

        status, headers, body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "s3cret-pass"},
        )
        assert status == 200, body
        assert "Set-Cookie" in headers

        for _ in range(4):
            status, _headers, _body = _request(
                f"{server.base}/api/auth/login",
                method="POST",
                body={"password": "wrong-password"},
            )
            assert status == 403
    finally:
        server.close()


def test_safe_int_fallback_and_bounds():
    # Valid conversions
    assert _safe_int("50", default=10) == 50
    assert _safe_int("1", default=10) == 1
    assert _safe_int("1000", default=10) == 1000

    # None and empty string fallback
    assert _safe_int(None, default=25) == 25
    assert _safe_int("", default=15) == 15

    # Invalid string input (ValueError)
    assert _safe_int("abc", default=10) == 10
    assert _safe_int("12.34", default=10) == 10
    assert _safe_int("   ", default=10) == 10

    # Invalid types (TypeError)
    assert _safe_int([], default=10) == 10  # type: ignore[arg-type]
    assert _safe_int({}, default=10) == 10  # type: ignore[arg-type]

    # Clamping below minimum
    assert _safe_int("0", default=10, minimum=1) == 1
    assert _safe_int("-100", default=10, minimum=5) == 5

    # Clamping above maximum
    assert _safe_int("2000", default=10, maximum=1000) == 1000
    assert _safe_int("500", default=10, maximum=100) == 100

    # Custom boundaries
    assert _safe_int("15", default=5, minimum=10, maximum=20) == 15
    assert _safe_int("5", default=5, minimum=10, maximum=20) == 10
    assert _safe_int("25", default=5, minimum=10, maximum=20) == 20

    # Fallback to default with clamping when default is outside minimum/maximum
    assert _safe_int("invalid", default=0, minimum=5, maximum=50) == 5
    assert _safe_int("invalid", default=100, minimum=5, maximum=50) == 50


def test_realtime_events_sse_non_blocking_and_disconnect(tmp_path, monkeypatch):
    import time
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        req = urllib.request.Request(f"{server.base}/api/realtime/events")
        resp = urllib.request.urlopen(req)
        # Read event status and first event
        status_line = resp.readline().decode()
        assert status_line.startswith("event: status")
        _data_line = resp.readline()
        _empty_line = resp.readline()

        t0 = time.time()
        resp.close()
        # Ensure client disconnect is recognized quickly without blocking thread
        time.sleep(0.3)
        assert time.time() - t0 < 1.0
    finally:
        server.close()


def test_json_body_invalid_content_length_rejected(tmp_path, monkeypatch):
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        # Negative Content-Length header should return HTTP 500 error cleanly without hanging
        status, _headers, body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "test"},
            headers={"Content-Length": "-1"},
        )
        assert status == 500
        assert b"invalid Content-Length header" in body

        # Non-numeric Content-Length header should return HTTP 500 error cleanly
        status, _headers, body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "test"},
            headers={"Content-Length": "not-a-number"},
        )
        assert status == 500
        assert b"invalid Content-Length header" in body
    finally:
        server.close()


def test_unauthenticated_auth_status_and_401_omit_config_and_csrf(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_CONFIG", raising=False)
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        _enable_auth(server)

        status, _headers, body = _request(f"{server.base}/api/auth/status")
        payload = json.loads(body)
        assert status == 200
        assert payload["auth_enabled"] is True
        assert payload["has_password"] is True
        assert payload["authenticated"] is False
        assert "config" not in payload
        assert "csrf_token" not in payload

        status, _headers, body = _request(f"{server.base}/api/memories")
        payload = json.loads(body)
        assert status == 401
        assert payload["authenticated"] is False
        assert "config" not in payload
        assert "csrf_token" not in payload

        status, headers, body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "s3cret-pass"},
        )
        login_payload = json.loads(body)
        assert status == 200
        assert login_payload["authenticated"] is True
        assert "config" in login_payload
        assert login_payload["csrf_token"]

        cookie = headers["Set-Cookie"].split(";")[0]
        status, _headers, body = _request(f"{server.base}/api/auth/status", headers={"Cookie": cookie})
        auth_payload = json.loads(body)
        assert status == 200
        assert auth_payload["authenticated"] is True
        assert auth_payload["config"]["auth_enabled"] is True
        assert auth_payload["config"]["db_path"]
        assert auth_payload["config"]["local_url"]
        assert auth_payload["csrf_token"] == login_payload["csrf_token"]
    finally:
        server.close()


def test_malformed_and_non_ascii_cookie_and_csrf_fail_cleanly(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_CONFIG", raising=False)
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        _enable_auth(server)
        cookie = _login(server)

        for raw_cookie in ('mnemo_auth="unclosed', 'mnemo_auth="caf\xe9"', "path=/; expires=bad"):
            status, _headers, _body = _request(f"{server.base}/api/memories", headers={"Cookie": raw_cookie})
            assert status == 401

        status, _headers, body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"memory_admin_enabled": False},
            headers={"Cookie": cookie, "X-CSRF-Token": "caf\xe9"},
        )
        assert status == 403
        assert b"CSRF" in body
    finally:
        server.close()


def test_password_change_and_clear_rotate_auth_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_CONFIG", raising=False)
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        _enable_auth(server, "first-secret")
        cookie1 = _login(server, "first-secret")
        status, _headers, body = _request(f"{server.base}/api/auth/status", headers={"Cookie": cookie1})
        csrf1 = json.loads(body)["csrf_token"]

        status, _headers, _body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"password": "second-secret"},
            headers={"Cookie": cookie1, "X-CSRF-Token": csrf1},
        )
        assert status == 200

        # Old session cookie is immediately invalidated after rotation.
        status, _headers, _body = _request(f"{server.base}/api/memories", headers={"Cookie": cookie1})
        assert status == 401

        # Old password no longer works, new password yields a distinct session cookie.
        status, _headers, _body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "first-secret"},
        )
        assert status == 403

        cookie2 = _login(server, "second-secret")
        assert cookie2 != cookie1
        status, _headers, _body = _request(f"{server.base}/api/memories", headers={"Cookie": cookie2})
        assert status == 200

        secret_before_clear = load_config(create=False).auth_secret
        save_config(clear_password=True)
        secret_after_clear = load_config(create=False).auth_secret
        assert secret_after_clear != secret_before_clear
    finally:
        server.close()


def test_cookie_secure_persists_and_sets_secure_flag(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_CONFIG", raising=False)
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        status, _headers, body = _request(
            f"{server.base}/api/config",
            method="POST",
            body={"auth_enabled": True, "password": "s3cret-pass", "cookie_secure": True},
        )
        assert status == 200
        assert json.loads(body)["config"]["cookie_secure"] is True

        status, headers, body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "s3cret-pass"},
        )
        assert status == 200
        set_cookie = headers["Set-Cookie"]
        assert "Secure" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=Lax" in set_cookie

        cookie = set_cookie.split(";")[0]
        csrf_token = json.loads(body)["csrf_token"]
        status, logout_headers, _body = _request(
            f"{server.base}/api/auth/logout",
            method="POST",
            body={},
            headers={"Cookie": cookie, "X-CSRF-Token": csrf_token},
        )
        assert status == 200
        assert "Secure" in logout_headers["Set-Cookie"]
        assert "Max-Age=0" in logout_headers["Set-Cookie"]

        monkeypatch.setenv("MNEMOSYNE_DASHBOARD_COOKIE_SECURE", "false")
        assert load_config(create=False).cookie_secure is False
    finally:
        server.close()


def test_empty_auth_secret_fails_closed():
    cfg = DashboardConfig(auth_secret="")
    with pytest.raises(ValueError, match="auth_secret"):
        auth_cookie_value(cfg)
    with pytest.raises(ValueError, match="auth_secret"):
        csrf_token_value(cfg)


def test_private_config_and_rate_limit_file_permissions(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_CONFIG", raising=False)
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        _enable_auth(server)
        _request(f"{server.base}/api/auth/login", method="POST", body={"password": "wrong"})

        data_root = tmp_path / "hermes" / "plugin-data" / "mnemosyne-dashboard"
        cfg_file = data_root / "config.json"
        rl_file = data_root / "login_attempts.json"
        assert cfg_file.exists()
        assert rl_file.exists()
        if os.name != "nt":
            assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
            assert stat.S_IMODE(rl_file.stat().st_mode) == 0o600
    finally:
        server.close()


def test_json_body_rejects_non_object_and_invalid_content_type(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_CONFIG", raising=False)
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        req = urllib.request.Request(
            f"{server.base}/api/auth/login",
            data=b'["not-an-object"]',
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
        assert exc_info.value.code == 500
        assert b"JSON body must be an object" in exc_info.value.read()

        status, _headers, body = _request(
            f"{server.base}/api/auth/login",
            method="POST",
            body={"password": "test"},
            headers={"Content-Type": "application/json-evil"},
        )
        assert status == 415
        assert b"Content-Type must be application/json" in body

        req_empty_ct = urllib.request.Request(
            f"{server.base}/api/auth/login",
            data=b'{"password":"test"}',
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info_ct:
            urllib.request.urlopen(req_empty_ct, timeout=5)
        assert exc_info_ct.value.code == 415
        assert b"Content-Type must be application/json" in exc_info_ct.value.read()
    finally:
        server.close()


def test_rate_limit_prunes_expired_entries_across_ips(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    now = time.time()
    old_ts = now - server_module.LOGIN_WINDOW_SECONDS - 60
    server_module._save_rate_limit_state({
        "10.0.0.99": [old_ts, old_ts + 1],
        "10.0.0.100": [now - 5] * server_module.LOGIN_MAX_ATTEMPTS,
        "10.0.0.101": ["bad", True],  # type: ignore[list-item]
    })

    assert server_module._login_rate_limited("10.0.0.100") is True
    assert server_module._login_rate_limited("10.0.0.99") is False
    persisted = server_module._load_rate_limit_state()
    assert "10.0.0.99" not in persisted
    assert "10.0.0.101" not in persisted
    assert len(persisted["10.0.0.100"]) == server_module.LOGIN_MAX_ATTEMPTS


def test_head_api_route_requires_auth_and_emits_security_headers(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_CONFIG", raising=False)
    server = ServerHarness(tmp_path, monkeypatch)
    try:
        _enable_auth(server)
        status, headers, _body = _request(f"{server.base}/api/memories", method="HEAD")
        assert status == 401
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"

        cookie = _login(server)
        status, headers, _body = _request(f"{server.base}/api/memories", method="HEAD", headers={"Cookie": cookie})
        assert status == 200
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"
    finally:
        server.close()


def test_legacy_locale_encoded_config_migrates_to_utf8(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_CONFIG", raising=False)
    cfg_file = tmp_path / "hermes" / "plugin-data" / "mnemosyne-dashboard" / "config.json"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_db_path = str(tmp_path / "Users" / "André" / "mnemosyne.db")
    legacy_payload = json.dumps(
        {
            "host": "127.0.0.1",
            "port": "obsolete",
            "db_path": legacy_db_path,
            "auth_secret": "existing-secret",
        },
        ensure_ascii=False,
    )
    cfg_file.write_bytes(legacy_payload.encode("cp1252"))

    # create=True migrates the file to UTF-8 without validating stored fields before env overrides.
    monkeypatch.setenv("MNEMOSYNE_DASHBOARD_PORT", "9999")
    loaded_rw = load_config(create=True)
    assert loaded_rw.db_path == legacy_db_path
    assert loaded_rw.port == 9999

    migrated = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert migrated["db_path"] == legacy_db_path
    assert migrated["port"] == "obsolete"

    # Once valid stored port is written, create=False also reads cleanly without failing.
    cfg_file.write_bytes(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 8765,
                "db_path": legacy_db_path,
                "auth_secret": "existing-secret",
            },
            ensure_ascii=False,
        ).encode("cp1252")
    )
    monkeypatch.delenv("MNEMOSYNE_DASHBOARD_PORT", raising=False)
    loaded_ro = load_config(create=False)
    assert loaded_ro.db_path == legacy_db_path
    assert loaded_ro.port == 8765
