"""Regression tests for scripts/ops hardening (Wave 3 Worker 5)."""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
OPS_DIR = REPO_ROOT / "scripts" / "ops"


def _load_ops_module(name: str):
    path = OPS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"ops_test_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# start_dws_robot_receiver.py & start_tool_gateway.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mod_name", ["start_dws_robot_receiver", "start_tool_gateway"])
def test_launcher_expand_env_vars_fail_fast(mod_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_ops_module(mod_name)
    monkeypatch.setenv("KNOWN_TOKEN", "abc-123")
    monkeypatch.delenv("MISSING_SECRET_XYZ", raising=False)

    # Valid expansion works (including chained keys).
    resolved = mod.expand_env_vars({"A": "${KNOWN_TOKEN}", "B": "prefix-${A}"}, source="pilot-env.json")
    assert resolved == {"A": "abc-123", "B": "prefix-abc-123"}

    # Missing variable fails fast and does not mutate os.environ.
    monkeypatch.delenv("SHOULD_NOT_BE_SET", raising=False)
    with pytest.raises(RuntimeError, match="MISSING_SECRET_XYZ"):
        mod.expand_env_vars({"SHOULD_NOT_BE_SET": "ok", "BAD": "${MISSING_SECRET_XYZ}"}, source="pilot-env.json")
    assert "SHOULD_NOT_BE_SET" not in os.environ


def test_launcher_env_overrides_and_load_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recv = _load_ops_module("start_dws_robot_receiver")
    gw = _load_ops_module("start_tool_gateway")

    monkeypatch.setenv("NUVO_ERP_PILOT_ROOT", str(tmp_path / "pilot"))
    monkeypatch.setenv("PULSAR_ROOT", str(tmp_path / "pulsar"))
    assert recv._pilot_root() == tmp_path / "pilot"
    assert recv._repo_root() == tmp_path / "pulsar"
    assert gw._state_dir() == tmp_path / "pilot"
    assert gw._repo_dir() == tmp_path / "pulsar"

    env_file = tmp_path / "pilot-env.json"
    env_file.write_text(json.dumps({"SET_FIRST": "yes", "BAD_REF": "${NO_SUCH_ENV_VAR_99}"}), encoding="utf-8")
    monkeypatch.delenv("SET_FIRST", raising=False)
    monkeypatch.delenv("NO_SUCH_ENV_VAR_99", raising=False)
    with pytest.raises(RuntimeError, match="NO_SUCH_ENV_VAR_99"):
        recv.load_env(env_file)
    assert "SET_FIRST" not in os.environ
    with pytest.raises(RuntimeError, match="NO_SUCH_ENV_VAR_99"):
        gw._load_pilot_env(env_file)
    assert "SET_FIRST" not in os.environ


def test_tool_gateway_session_check_does_not_swallow_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    gw = _load_ops_module("start_tool_gateway")
    if os.name != "nt":
        with pytest.raises(RuntimeError, match="cannot determine Windows session id"):
            gw._get_session_id()
    monkeypatch.delenv("ALLOW_SESSION0", raising=False)
    if os.name != "nt":
        assert gw.main() == 2


def test_launcher_singleton_lock(tmp_path: Path) -> None:
    recv = _load_ops_module("start_dws_robot_receiver")
    gw = _load_ops_module("start_tool_gateway")
    lock_file = tmp_path / "logs" / "singleton.lock"
    assert recv.acquire_singleton_lock(lock_file) is True
    try:
        # Second acquisition via a separate fd must fail while first holds the lock.
        assert gw.acquire_singleton_lock(lock_file) is False
    finally:
        if recv._LOCK_FH is not None:
            recv._LOCK_FH.close()
            recv._LOCK_FH = None


# ---------------------------------------------------------------------------
# engram_dream_helper.py
# ---------------------------------------------------------------------------


def test_engram_load_admin_token_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    edh = _load_ops_module("engram_dream_helper")
    monkeypatch.delenv("ENG_PERM_ADMIN_TOKEN", raising=False)

    base_toml = tmp_path / "engram.toml"
    local_toml = tmp_path / "engram.local.toml"
    base_toml.write_text('[perm]\nadmin_token = "from-base-toml"\n', encoding="utf-8")
    cfg = {"engram_toml": str(base_toml)}

    # 1. Base engram.toml when neither env nor engram.local.toml exists
    assert edh.load_admin_token(cfg) == "from-base-toml"

    # 2. Sibling engram.local.toml overrides engram.toml
    local_toml.write_text('[perm]\nadmin_token = "from-local-toml"\n', encoding="utf-8-sig")
    assert edh.load_admin_token(cfg) == "from-local-toml"

    # 3. ENG_PERM_ADMIN_TOKEN overrides both files
    monkeypatch.setenv("ENG_PERM_ADMIN_TOKEN", "from-env-token")
    assert edh.load_admin_token(cfg) == "from-env-token"

    # 4. Fallback to [permissions] when [perm] is absent or non-dict
    monkeypatch.delenv("ENG_PERM_ADMIN_TOKEN", raising=False)
    perm_fallback_dir = tmp_path / "perm_fallback"
    perm_fallback_dir.mkdir()
    fb_toml = perm_fallback_dir / "engram.toml"
    fb_toml.write_text('[permissions]\nadmin_token = "from-permissions-section"\n', encoding="utf-8")
    assert edh.load_admin_token({"engram_toml": str(fb_toml)}) == "from-permissions-section"

    # [perm] takes precedence over [permissions]
    fb_toml.write_text(
        'perm = "not-a-dict"\n[permissions]\nadmin_token = "still-from-permissions"\n',
        encoding="utf-8",
    )
    assert edh.load_admin_token({"engram_toml": str(fb_toml)}) == "still-from-permissions"

    fb_toml.write_text(
        '[perm]\nadmin_token = "from-perm-wins"\n[permissions]\nadmin_token = "from-permissions-loses"\n',
        encoding="utf-8",
    )
    assert edh.load_admin_token({"engram_toml": str(fb_toml)}) == "from-perm-wins"

    # 5. Missing files & env returns empty string
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    assert edh.load_admin_token({"engram_toml": str(empty_dir / "missing.toml")}) == ""


def test_engram_http_json_token_scope_no_redirect_and_draft_no_admin_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import http.server
    import threading

    edh = _load_ops_module("engram_dream_helper")
    seen_requests: list[tuple[str, dict[str, str]]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "/admin/steal")
                self.end_headers()
                return
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            seen_requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            body = json.dumps({"slug": "draft-ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # Non-admin path MUST NOT receive X-Admin-Token even if admin_token passed
        st, _ = edh.http_json(base_url, "/draft", method="POST", payload={"a": 1}, admin_token="secret-adm")
        assert st == 200
        assert "x-admin-token" not in seen_requests[-1][1]

        # /admin/ path receives X-Admin-Token
        st_adm, _ = edh.http_json(base_url, "/admin/verify", method="GET", admin_token="secret-adm")
        assert st_adm == 200
        assert seen_requests[-1][1].get("x-admin-token") == "secret-adm"

        # Path traversal and scheme injection rejected before network call
        for bad_path in ("/admin/../draft", "/../secret", "http://evil.test/admin/x"):
            st_bad, res_bad = edh.http_json(base_url, bad_path, method="GET", admin_token="secret-adm")
            assert st_bad == 0
            assert "invalid_path" in str(res_bad)

        # Redirects MUST be blocked (no auto-follow)
        st_redir, res_redir = edh.http_json(base_url, "/redir", method="GET", admin_token="secret-adm")
        assert st_redir == 302
        assert "redirect_blocked" in str(res_redir)

        # cmd_write calling POST /draft MUST NOT pass admin_token
        spec_file = tmp_path / "draft_spec.json"
        spec_file.write_text(
            json.dumps(
                {
                    "slug": "clean-draft-node",
                    "title": "Clean draft",
                    "summary": "Summary",
                    "body": "Body without secrets.",
                    "scope": "global",
                }
            ),
            encoding="utf-8",
        )
        cfg = {
            "state_file": str(tmp_path / "state.json"),
            "engram_url": base_url,
            "engram_version": 6,
            "host_id": "test",
            "allowed_scope_prefixes": ["global"],
            "caps": {"max_write_per_run": 6, "max_retire_per_run": 8},
        }
        monkeypatch.setattr(edh, "ensure_backup", lambda _c, _st: (True, "ok"))
        monkeypatch.setenv("ENG_PERM_ADMIN_TOKEN", "must-not-hit-draft")
        rc = edh.cmd_write(cfg, argparse.Namespace(json_file=str(spec_file), dry_run=False, confirm_new=True))
        _ = capsys.readouterr()
        assert rc == 0
        assert seen_requests[-1][0] == "/draft"
        assert "x-admin-token" not in seen_requests[-1][1]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


def test_engram_erp_lib_mjs_permissions_fallback_and_redirect_error(tmp_path: Path) -> None:
    import http.server
    import shutil
    import subprocess
    import threading

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    lib_path = REPO_ROOT / "services" / "sksoft_erp" / "engram-erp-lib.mjs"
    home_dir = tmp_path / "engram_home"
    home_dir.mkdir()
    (home_dir / "engram.toml").write_text('[permissions]\nadmin_token = "mjs-perm-fallback"\n', encoding="utf-8")

    class _RedirHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/admin/redir":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/elsewhere")
                self.end_headers()
                return
            body = json.dumps({"token": self.headers.get("X-Admin-Token") or ""}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        script = f"""
import assert from 'node:assert/strict';
import {{ parseTomlAdminToken, loadAdminToken, api }} from {json.dumps(lib_path.as_uri())};

assert.equal(parseTomlAdminToken('[permissions]\\nadmin_token = "p1"\\n'), 'p1');
assert.equal(parseTomlAdminToken('[perm]\\nadmin_token = "p0"\\n[permissions]\\nadmin_token = "p1"\\n'), 'p0');
assert.equal(loadAdminToken(), 'mjs-perm-fallback');

const okAdmin = await api('GET', '/admin/check');
assert.equal(okAdmin.token, 'mjs-perm-fallback');

const okPublic = await api('GET', '/draft');
assert.equal(okPublic.token, '');

for (const badPath of ['/admin/../draft', 'http://evil.test/admin/x', 'relative']) {{
  await assert.rejects(() => api('GET', badPath), /invalid api path/);
}}

await assert.rejects(() => api('GET', '/admin/redir'));
console.log('MJS_OK');
"""
        env = dict(os.environ)
        env.pop("ENG_PERM_ADMIN_TOKEN", None)
        env["ENGRAM_ERP_HOME"] = str(home_dir)
        env["ENGRAM_CORE_URL"] = base_url
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"node failed: {proc.stdout}\n{proc.stderr}"
        assert "MJS_OK" in proc.stdout
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


def test_engram_load_state_fail_closed(tmp_path: Path) -> None:
    edh = _load_ops_module("engram_dream_helper")
    state_file = tmp_path / "state.json"
    cfg = {"state_file": str(state_file)}

    # Non-existent state starts cleanly.
    init_state = edh.load_state(cfg)
    assert init_state["daily_counts"] == {}

    # Corrupt JSON must raise instead of resetting daily_counts.
    state_file.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="fail_closed"):
        edh.load_state(cfg)

    # Wrong top-level type must raise.
    state_file.write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="fail_closed"):
        edh.load_state(cfg)

    # Invalid daily_counts type must raise.
    state_file.write_text(json.dumps({"daily_counts": ["bad"]}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="fail_closed"):
        edh.load_state(cfg)

    # Directory in place of file must raise.
    dir_state = tmp_path / "state_dir"
    dir_state.mkdir()
    with pytest.raises(RuntimeError, match="fail_closed"):
        edh.load_state({"state_file": str(dir_state)})


def test_engram_save_state_atomic_with_lock(tmp_path: Path) -> None:
    edh = _load_ops_module("engram_dream_helper")
    state_file = tmp_path / "state.json"
    cfg = {"state_file": str(state_file)}
    payload = {"run_count": 3, "daily_counts": {"2026-12-23": {"retired": 1, "written": 2}}, "current_run": {}}
    edh.save_state(cfg, payload)
    assert json.loads(state_file.read_text(encoding="utf-8"))["run_count"] == 3
    assert (tmp_path / "state.json.lock").exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_engram_retire_edge_failure_returns_non_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    edh = _load_ops_module("engram_dream_helper")
    cfg = {
        "state_file": str(tmp_path / "state.json"),
        "engram_url": "http://127.0.0.1:8700",
        "caps": {"max_retire_per_run": 8},
    }
    monkeypatch.setattr(edh, "check_node_protected", lambda _c, _s: (True, {"lifecycle": "active"}))
    monkeypatch.setattr(edh, "ensure_backup", lambda _c, _st: (True, "ok"))
    monkeypatch.setattr(edh, "load_admin_token", lambda _c: "tok")

    def fake_http(_url: str, path: str, method: str = "GET", payload: Any = None, admin_token: str | None = None):
        if path == "/admin/lifecycle":
            return 200, {"ok": True}
        if path == "/admin/edge":
            return 500, {"error": "edge boom"}
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(edh, "http_json", fake_http)
    args = argparse.Namespace(slug="old-node", lifecycle="retired", superseded_by="new-node", reason="dup", dry_run=False)
    rc = edh.cmd_retire(cfg, args)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["ok"] is False
    assert out["error"] == "edge_insert_failed_after_lifecycle"


def test_engram_write_v5_edge_failure_returns_non_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    edh = _load_ops_module("engram_dream_helper")
    spec_file = tmp_path / "note.json"
    spec_file.write_text(
        json.dumps(
            {
                "slug": "new-node-v5",
                "title": "New node",
                "summary": "Updated summary",
                "body": "Body text with no secrets.",
                "scope": "global",
                "supersedes": ["old-node-v5"],
            }
        ),
        encoding="utf-8",
    )
    cfg = {
        "state_file": str(tmp_path / "state.json"),
        "engram_url": "http://127.0.0.1:8700",
        "engram_version": 5,
        "host_id": "test",
        "allowed_scope_prefixes": ["global"],
        "caps": {"max_write_per_run": 6, "max_retire_per_run": 8},
    }
    monkeypatch.setattr(edh, "check_node_protected", lambda _c, _s: (True, {"lifecycle": "active"}))
    monkeypatch.setattr(edh, "ensure_backup", lambda _c, _st: (True, "ok"))
    monkeypatch.setattr(edh, "load_admin_token", lambda _c: "tok")

    def fake_http(_url: str, path: str, method: str = "GET", payload: Any = None, admin_token: str | None = None):
        if path == "/draft":
            return 200, {"slug": "new-node-v5"}
        if path == "/admin/lifecycle":
            return 200, {"ok": True}
        if path == "/admin/edge":
            return 502, {"error": "edge gateway error"}
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(edh, "http_json", fake_http)
    args = argparse.Namespace(json_file=str(spec_file), dry_run=False, confirm_new=False)
    rc = edh.cmd_write(cfg, args)
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["ok"] is False
    assert out["error"] == "post_draft_supersedes_failed"


def test_engram_collect_no_250_item_truncation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    edh = _load_ops_module("engram_dream_helper")
    db_path = tmp_path / "engram.db"
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE node (
            slug TEXT PRIMARY KEY,
            scope_ref TEXT,
            title TEXT,
            summary TEXT,
            body TEXT,
            envelope TEXT,
            lifecycle TEXT,
            superseded_by TEXT,
            born_at TEXT,
            author TEXT
        );
        CREATE TABLE edge (src TEXT, dst TEXT, kind TEXT, visibility TEXT);
        CREATE TABLE audit_log (ts TEXT, target TEXT);
        """
    )
    # Place duplicate pair at indices 0 and 1, followed by 280 unrelated nodes so old [-250:] slice misses them.
    con.execute(
        "INSERT INTO node VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("dup-a", "global", "alpha beta gamma delta", "s", "b", "{}", "active", None, "2026-01-01T00:00:00Z", "u"),
    )
    con.execute(
        "INSERT INTO node VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("dup-b", "global", "alpha beta gamma delta", "s", "b", "{}", "active", None, "2026-01-01T00:00:01Z", "u"),
    )
    for idx in range(280):
        con.execute(
            "INSERT INTO node VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"uniq-{idx}",
                "global",
                f"toka{idx} tokb{idx} tokc{idx} tokd{idx}",
                "s",
                "b",
                "{}",
                "active",
                None,
                "2026-01-02T00:00:00Z",
                "u",
            ),
        )
    con.commit()
    con.close()

    cfg = {
        "engram_db": str(db_path),
        "engram_url": "http://127.0.0.1:8700",
        "sources": {"engram_db": str(db_path)},
        "allowed_scope_prefixes": ["global"],
    }
    monkeypatch.setattr(edh, "load_admin_token", lambda _c: "tok")
    monkeypatch.setattr(edh, "http_json", lambda *_a, **_kw: (200, {"ok": True}))
    delta = edh.collect_engram_delta(
        cfg,
        dt.datetime(2026, 12, 1, tzinfo=dt.UTC),
        dt.datetime(2026, 12, 23, tzinfo=dt.UTC),
    )
    assert delta["duplicate_clusters_total"] >= 1
    slug_sets = [{item["slug"] for item in grp} for grp in delta["duplicate_title_clusters"]]
    assert {"dup-a", "dup-b"} in slug_sets


# ---------------------------------------------------------------------------
# check_prod_drift.py
# ---------------------------------------------------------------------------


def test_drift_mappings_use_services_kustom_qms_and_exist() -> None:
    drift = _load_ops_module("check_prod_drift")
    for m in drift.DEFAULT_MAPPINGS:
        assert not m.repo_rel.startswith("vendor/kustom-qms/"), m.repo_rel
        assert (REPO_ROOT / m.repo_rel).is_file(), f"missing repo source: {m.repo_rel}"


def test_drift_check_and_sync_temp_dirs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    drift = _load_ops_module("check_prod_drift")
    sim_repo = tmp_path / "repo"
    sim_prod = tmp_path / "prod"
    for m in drift.DEFAULT_MAPPINGS:
        repo_file = sim_repo / m.repo_rel
        repo_file.parent.mkdir(parents=True, exist_ok=True)
        content = f"repo-content:{m.repo_rel}\n".encode()
        repo_file.write_bytes(content)

        rel = drift._prod_rel_from_win_path(m.prod_path)
        prod_file = sim_prod / rel
        prod_file.parent.mkdir(parents=True, exist_ok=True)
        prod_file.write_bytes(content)

    # 1. Exact match -> exit 0, 0 drift.
    rc = drift.main(["--repo-root", str(sim_repo), "--prod-root", str(sim_prod), "--check", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert report["ok"] is True
    assert report["summary"]["non_ok"] == 0

    # 2. Introduce one drifted file and one missing prod file -> exit 1.
    drifted_m = drift.DEFAULT_MAPPINGS[0]
    missing_m = drift.DEFAULT_MAPPINGS[1]
    drifted_prod = sim_prod / drift._prod_rel_from_win_path(drifted_m.prod_path)
    missing_prod = sim_prod / drift._prod_rel_from_win_path(missing_m.prod_path)
    drifted_prod.write_bytes(b"old-prod-bytes\n")
    missing_prod.unlink()

    rc = drift.main(["--repo-root", str(sim_repo), "--prod-root", str(sim_prod), "--check", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert report["summary"]["drifted"] == 1
    assert report["summary"]["missing_prod"] == 1

    # 3. Invalid backup tag is rejected.
    rc = drift.main(
        ["--repo-root", str(sim_repo), "--prod-root", str(sim_prod), "--sync", "--backup-tag", "../bad", "--json"]
    )
    _ = capsys.readouterr().out
    assert rc == 1

    # 4. Atomic sync creates .bak-<tag>, syncs missing & drifted, re-verifies 0 drift.
    rc = drift.main(
        ["--repo-root", str(sim_repo), "--prod-root", str(sim_prod), "--sync", "--backup-tag", "20261223-t1", "--json"]
    )
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert report["ok"] is True
    assert report["synced_count"] == 2
    assert report["summary"]["non_ok"] == 0
    bak = drifted_prod.with_name(drifted_prod.name + ".bak-20261223-t1")
    assert bak.read_bytes() == b"old-prod-bytes\n"
    assert missing_prod.read_bytes() == (sim_repo / missing_m.repo_rel).read_bytes()
    assert list(sim_prod.rglob("*.tmp.*")) == []

    # 5. Missing repo source aborts sync fail-closed without overwriting prod.
    (sim_repo / drifted_m.repo_rel).unlink()
    drifted_prod.write_bytes(b"keep-me\n")
    rc = drift.main(
        ["--repo-root", str(sim_repo), "--prod-root", str(sim_prod), "--sync", "--backup-tag", "20261223-t2", "--json"]
    )
    report = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert report["ok"] is False
    assert drifted_prod.read_bytes() == b"keep-me\n"


# ---------------------------------------------------------------------------
# Static hardening invariants for SQL / AGENTS.md / PowerShell ops scripts
# ---------------------------------------------------------------------------


def test_sql_agents_and_ps1_invariants() -> None:
    sql = (OPS_DIR / "create_ro_sql_logins.sql").read_text(encoding="utf-8")
    assert "<CHANGE_ME_STRONG_PASSWORD>" in sql
    assert "SQL Server 2000" in sql
    assert "SQL Server 2012" in sql
    assert "db_datareader" in sql
    assert "db_denydatawriter" in sql
    assert "dbo.xt_yh" in sql

    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "修改既有打印/文档模板必须先在沙箱出图与原件并排核对" in agents
    assert "新增第 4 张以上 OA 单据需抽离声明式注册表" in agents

    erp_backup = (OPS_DIR / "erp-backup.ps1").read_text(encoding="utf-8")
    assert "Global\\sksoft-erp-backup" in erp_backup
    assert "AbandonedMutexException" in erp_backup
    assert "Join-Path $remoteDir '*'" not in erp_backup
    assert "_staging_" in erp_backup
    assert "0xAA" in erp_backup

    stack_ps1 = (OPS_DIR / "start-pulsar-stack.ps1").read_text(encoding="utf-8-sig")
    assert "Global\\PulsarCutoverStack" in stack_ps1
    assert "AbandonedMutexException" in stack_ps1
    assert "$ErrorActionPreference = 'Stop'" in stack_ps1
    assert "exit 1" in stack_ps1

    tunnel_ps1 = (OPS_DIR / "start-meeting-tunnel.ps1").read_text(encoding="utf-8-sig")
    assert "Global\\PulsarMeetingTunnel" in tunnel_ps1
    assert "AbandonedMutexException" in tunnel_ps1
    assert "File]::Replace" in tunnel_ps1
    assert "[NullString]::Value" in tunnel_ps1


def test_no_file_replace_with_bare_null_in_powershell():
    """PS 5.1 coerces $null to empty string in [System.IO.File]::Replace, throwing legal-form errors."""
    repo_root = OPS_DIR.parents[1]
    offenders: list[str] = []
    for path in list(repo_root.rglob("*.ps1")) + [OPS_DIR / "check_prod_drift.py"]:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        for idx, line in enumerate(text.splitlines(), 1):
            if "File]::Replace(" in line and "$null" in line:
                offenders.append(f"{path.relative_to(repo_root)}:{idx}: {line.strip()}")
    assert not offenders, f"Found bare $null in File::Replace: {offenders}"


def test_start_pulsar_stack_manages_smt_pda_8860():
    """start-pulsar-stack.ps1 stays single-BOM+CRLF and manages detached SMT-PDA 8860 self-heal."""
    import re

    stack_raw = (OPS_DIR / "start-pulsar-stack.ps1").read_bytes()
    assert stack_raw.startswith(b"\xef\xbb\xbf")
    assert not stack_raw[3:].startswith(b"\xef\xbb\xbf"), "duplicate UTF-8 BOM"
    assert b"\n" not in stack_raw.replace(b"\r\n", b"")
    assert b"\r" not in stack_raw.replace(b"\r\n", b"")
    stack_txt = stack_raw[3:].decode("utf-8")

    # Section 8 markers, production defaults, and launch contract
    assert "# 8) SMT-PDA HTTP server" in stack_txt
    sec8 = stack_txt.split("# 8) SMT-PDA HTTP server", 1)[1]
    assert r"C:\Users\pc\AppData\Local\Programs\Python\Python312\python.exe" in sec8
    assert r"D:\work\nuvo_agent\services\erp_platform\tools\smt-pda\server.py" in sec8
    assert r"D:\work\sksoft-erp\sessions\erp-wly-newnuvo.json" in sec8
    assert r"D:\work\erp-state" in sec8
    for tok in (
        "NUVO_SMT_PDA_PYTHON",
        "NUVO_SMT_PDA_SERVER",
        "NUVO_SMT_PDA_SESSION_FILE",
        "NUVO_ERP_STATE_DIR",
        "ERP_STATE_DIR",
        "SMT_STATE_DB",
        "GetFullPath",
        "Get-NetTCPConnection -State Listen -LocalPort 8860",
        "'0.0.0.0', '::'",
        "smt-pda*server.py*",
        "'-u', '-X', 'utf8'",
        "'--host', '0.0.0.0', '--port', '8860', '--commit', '--session-file'",
        "-WorkingDirectory",
        "-WindowStyle Hidden -PassThru",
        "HasExited",
        ".prev",
        "-RedirectStandardOutput",
        "-RedirectStandardError",
        "http://127.0.0.1:8860/api/health",
        "-TimeoutMs 12000 -RequireJsonOk",
        "-ne 'commit'",
        "erp_ping.ok -ne $true",
        "qms_shares_ok -ne $true",
        "-Encoding UTF8",
        "Add-Failure 'smt-pda-8860'",
    ):
        assert tok in sec8, f"missing token in section 8: {tok!r}"
    # No misleading Busy swallow for multi-threaded ThreadingHTTPServer
    assert "smt-pda busy" not in sec8.lower()

    # Status summary format placeholders must match -f argument count
    m = re.search(r'Write-Log \("status ([^"]+)" -f ([^)\r\n]+)\)', stack_txt)
    assert m is not None, "status summary Write-Log missing"
    fmt, args_str = m.group(1), m.group(2)
    placeholders = [int(x) for x in re.findall(r"\{(\d+)\}", fmt)]
    args = [a.strip() for a in args_str.split(",") if a.strip()]
    assert placeholders == list(range(len(args))), f"placeholder mismatch: {placeholders} vs {args}"
    assert "smt-pda=" in fmt
    assert "failures=" in fmt
    assert "$smtStatus" in args
    assert args[-1] == "$failures.Count"


def test_start_pulsar_stack_self_heals_track_a_18924():
    """start-pulsar-stack.ps1 section 7 detects refused/2x unhealthy 18924, guards PID reuse/orphans, rotates .prev."""
    stack_raw = (OPS_DIR / "start-pulsar-stack.ps1").read_bytes()
    assert stack_raw.startswith(b"\xef\xbb\xbf")
    assert not stack_raw[3:].startswith(b"\xef\xbb\xbf"), "duplicate UTF-8 BOM"
    assert b"\n" not in stack_raw.replace(b"\r\n", b"")
    assert b"\r" not in stack_raw.replace(b"\r\n", b"")
    stack_txt = stack_raw[3:].decode("utf-8")

    # Test-HttpHealth exposes SocketErrorCode & InnerException for PS 5.1 refused/reset matching
    assert "SocketErrorCode" in stack_txt
    assert "InnerException" in stack_txt

    sec7 = stack_txt.split("# 7) Track A persistent browser daemon", 1)[1].split("# 8) SMT-PDA HTTP server", 1)[0]
    for tok in (
        "track-a-unhealthy.json",
        "function Clear-OrphanTrackABrowsers",
        "function Read-TrackAUnhealthyState",
        "function Write-TrackAUnhealthyState",
        "function Start-TrackABrowser",
        "function Stop-TrackABrowserTree",
        "10061|10054|forcibly closed|强迫关闭|ConnectFailure|ConnectionClosed|ReceiveFailure",
        "Name -notlike 'python*'",
        "track_a_daemon.py*",
        "CreationDate",
        "HasExited",
        "$unhealthyCount -ge 2",
        "ParentProcessId",
        "Stop-Process -Id",
        ".prev",
        "self-heal triggered",
        "self-heal recovered",
        "Remove-Item -LiteralPath $browserUnhealthyFile",
        "track-a-browser busy",
    ):
        assert tok in sec7, f"missing token in section 7: {tok!r}"


# ---------------------------------------------------------------------------
# check_repo_contracts: extension vs Tool-Gateway direct tool collision gate
# ---------------------------------------------------------------------------


def test_check_extension_gateway_tool_collisions_passes_repo_and_catches_conflicts(
    tmp_path: Path,
) -> None:
    contracts = _load_ops_module("check_repo_contracts")

    # 1. Real repository passes and includes the check in standalone run_all_checks.
    assert contracts.check_extension_gateway_tool_collisions(REPO_ROOT) == []
    report = contracts.run_all_checks(REPO_ROOT, allow_standalone=True)
    assert "extension_gateway_tool_collisions" in report["checks_run"]

    # 2. Synthetic repo with an active extension registering `audio_transcribe` MUST FAIL.
    sim_root = tmp_path / "sim_repo"
    (sim_root / "config").mkdir(parents=True)
    (sim_root / "adapters" / "media").mkdir(parents=True)
    (sim_root / "extensions").mkdir(parents=True)

    (sim_root / "adapters" / "media" / "audio_transcribe_service.py").write_text(
        'def describe_tools():\n    return {"tools": [{"name": "audio_transcribe", "inputSchema": {"type": "object"}}]}\n',
        encoding="utf-8",
    )
    (sim_root / "config" / "tool-gateway.example.json").write_text(
        json.dumps(
            {
                "services": {
                    "audio_transcribe": {
                        "kind": "exec",
                        "exposure": "direct",
                        "command": ["python", "D:/work/nuvo_agent/adapters/media/audio_transcribe_service.py"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (sim_root / "extensions" / "_helper.ts").write_text(
        'export const ignored = () => pi.registerTool({ name: "audio_transcribe" });\n',
        encoding="utf-8",
    )
    (sim_root / "extensions" / "rogue_audio.ts").write_text(
        'export default function (pi: any) { pi.registerTool({ name: "audio_transcribe", description: "dup" }); }\n',
        encoding="utf-8",
    )

    errs_active = contracts.check_extension_gateway_tool_collisions(
        sim_root, retired_extensions=frozenset()
    )
    assert any("audio_transcribe" in e and "gateway_direct" in e for e in errs_active), errs_active

    # 3. Moving the colliding extension to retired list passes (and proves anti-drift passes).
    (sim_root / "extensions" / "rogue_audio.ts").unlink()
    (sim_root / "extensions" / "audio_transcribe_tool.ts").write_text(
        'export default function (pi: any) { pi.registerTool({ name: "audio_transcribe", description: "retired" }); }\n',
        encoding="utf-8",
    )
    assert (
        contracts.check_extension_gateway_tool_collisions(
            sim_root, retired_extensions=frozenset({"audio_transcribe_tool.ts"})
        )
        == []
    )

    # 4. Collisions with gateway meta tools, pi_extension built-ins, and duplicate extensions fail.
    (sim_root / "extensions" / "bad_meta.ts").write_text(
        'export default function (pi: any) { pi.registerTool({ name: "load_tool_group" }); pi.registerTool({ name: "report_bug" }); }\n',
        encoding="utf-8",
    )
    (sim_root / "extensions" / "dup_a.ts").write_text(
        'export default function (pi: any) { pi.registerTool({ name: "custom_shared" }); }\n',
        encoding="utf-8",
    )
    (sim_root / "extensions" / "dup_b.ts").write_text(
        'export default function (pi: any) { pi.registerTool({ name: "custom_shared" }); }\n',
        encoding="utf-8",
    )
    errs_multi = contracts.check_extension_gateway_tool_collisions(
        sim_root, retired_extensions=frozenset({"audio_transcribe_tool.ts"})
    )
    assert any("load_tool_group" in e and "gateway_meta" in e for e in errs_multi), errs_multi
    assert any("report_bug" in e and "pi_builtin" in e for e in errs_multi), errs_multi
    assert any("custom_shared" in e and "duplicate_extension" in e for e in errs_multi), errs_multi

    # 5. Anti-drift: retired extension whose tool is no longer direct in gateway example fails.
    for extra in ("bad_meta.ts", "dup_a.ts", "dup_b.ts"):
        (sim_root / "extensions" / extra).unlink()
    (sim_root / "extensions" / "deliver_file_tool.ts").write_text(
        'export default function (pi: any) { pi.registerTool({ name: "deliver_file" }); }\n',
        encoding="utf-8",
    )
    errs_drift = contracts.check_extension_gateway_tool_collisions(
        sim_root, retired_extensions=frozenset({"audio_transcribe_tool.ts", "deliver_file_tool.ts"})
    )
    assert any("RETIRED_GATEWAY_EXTENSIONS drift" in e and "deliver_file" in e for e in errs_drift), errs_drift

    # 6. Zombie retired entry not present under extensions/ fails.
    (sim_root / "extensions" / "deliver_file_tool.ts").unlink()
    errs_zombie = contracts.check_extension_gateway_tool_collisions(
        sim_root, retired_extensions=frozenset({"audio_transcribe_tool.ts", "ghost_missing.ts"})
    )
    assert any("zombie" in e and "ghost_missing.ts" in e for e in errs_zombie), errs_zombie

    # 7. Fallback TS extractor matches pi_smoke on stringified `{ name: "fake" }`, multi-arg calls, and block comments.
    tricky_ts = sim_root / "extensions" / "tricky_syntax.ts"
    tricky_ts.write_text(
        "export default function (pi: any) {\n"
        "  pi.registerTool({\n"
        "    description: '{ name: \"fake_in_string\" }',\n"
        "    name: 'real_after_string',\n"
        "  });\n"
        "  pi.registerTool(wrap({ name: 'nested_wrap_arg' }), /*gap*/{ name: 'multi_arg_real' });\n"
        "}\n",
        encoding="utf-8",
    )
    fallback_names = contracts._extract_ts_registered_tool_names_fallback(tricky_ts)
    assert fallback_names == {"real_after_string", "multi_arg_real"}

    # 8. `_extract_adapter_tool_names_ast` prefers publicName/public_name and `_collect_gateway_direct_tools`
    #    includes `direct_tools` promoted from deferred services.
    (sim_root / "adapters" / "media" / "audio_transcribe_service.py").write_text(
        'def describe_tools():\n'
        '    return {"tools": [{"name": "mcp__audio_transcribe__raw_asr", "publicName": "audio_transcribe_pub", "inputSchema": {"type": "object"}}]}\n',
        encoding="utf-8",
    )
    (sim_root / "config" / "tool-gateway.example.json").write_text(
        json.dumps(
            {
                "services": {
                    "audio_transcribe": {
                        "kind": "exec",
                        "exposure": "direct",
                        "command": ["python", "D:/work/nuvo_agent/adapters/media/audio_transcribe_service.py"],
                    },
                    "erp": {
                        "kind": "exec",
                        "exposure": "deferred",
                        "group": "erp",
                        "direct_tools": ["mcp__erp__erp_quick_ping", "erp_direct_alias"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    direct_tools, direct_errs = contracts._collect_gateway_direct_tools(sim_root)
    assert direct_errs == []
    assert direct_tools == {"audio_transcribe_pub", "erp_quick_ping", "erp_direct_alias"}
