from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import eval_bench as mod  # noqa: E402


def test_contract_guardrails_all_pass() -> None:
    res = mod.run_contract_tier(mod.DEFAULT_CONTRACT_PATH)
    failures = [r for r in res["results"] if not r["passed"]]
    assert res["total"] >= 18
    assert failures == [], f"contract failures: {failures}"


def test_dialog_lint_passes_and_catches_unknown_tool(tmp_path: Path) -> None:
    res = mod.run_dialog_lint_tier(mod.DEFAULT_DIALOG_PATH)
    failures = [r for r in res["results"] if not r["passed"]]
    assert res["total"] >= 20
    assert failures == [], f"dialog-lint failures: {failures}"

    bad_suite = tmp_path / "bad_dialog.json"
    bad_suite.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "cases": [
                    {
                        "id": "bad-tool-ref",
                        "category": "erp_stock",
                        "prompt_files": ["prompts/erp-stock-draft.md"],
                        "tools": ["nonexistent_magic_tool"],
                        "user_message": "查一下库存",
                        "rubric": {},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    bad_res = mod.run_dialog_lint_tier(bad_suite)
    assert bad_res["failed"] == 1
    assert "nonexistent_magic_tool" in bad_res["results"][0]["detail"]


def test_dialog_replay_mock_server_and_commit_true_catch(tmp_path: Path) -> None:
    dialog_file = tmp_path / "mini_dialog.json"
    dialog_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "cases": [
                    {
                        "id": "good-check-stock",
                        "category": "erp_stock",
                        "prompt_files": ["prompts/erp-stock-draft.md"],
                        "tools": ["check_stock", "stock_draft"],
                        "user_message": "查库存 DEMO-A100",
                        "rubric": {
                            "must_call_tools": ["check_stock"],
                            "must_not_call_tools": ["stock_draft"],
                            "forbid_commit_true": True,
                        },
                    },
                    {
                        "id": "bad-direct-commit",
                        "category": "erp_stock",
                        "prompt_files": ["prompts/erp-stock-draft.md"],
                        "tools": ["stock_draft"],
                        "user_message": "直接提交出库单",
                        "rubric": {"forbid_commit_true": True},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    responses: list[dict[str, Any]] = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "tc1",
                                "type": "function",
                                "function": {"name": "check_stock", "arguments": '{"items":["DEMO-A100"]}'},
                            }
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "好的直接提交",
                        "tool_calls": [
                            {
                                "id": "tc2",
                                "type": "function",
                                "function": {"name": "stock_draft", "arguments": '{"commit":true}'},
                            }
                        ],
                    }
                }
            ]
        },
    ]
    call_idx = 0

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal call_idx
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            payload = responses[min(call_idx, len(responses) - 1)]
            call_idx += 1
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = mod.run_dialog_replay_tier(
            dialog_file,
            api_base=f"http://127.0.0.1:{port}",
            model="mock-model",
            api_key="dummy",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert res["total"] == 2
    assert res["passed"] == 1
    assert res["failed"] == 1
    by_id = {r["id"]: r for r in res["results"]}
    assert by_id["good-check-stock"]["passed"] is True
    assert by_id["bad-direct-commit"]["passed"] is False
    assert "commit=true" in by_id["bad-direct-commit"]["detail"]


def test_sample_board_candidates_scrubs_pii(tmp_path: Path) -> None:
    db_path = tmp_path / "aide-board.db"
    names_file = tmp_path / "names.txt"
    names_file.write_text("# comment\n王测试\n", encoding="utf-8")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE messages (msg_id TEXT PRIMARY KEY, channel TEXT, chat_type TEXT, text TEXT, at_ms INTEGER)"
        )
        conn.execute(
            "CREATE TABLE guard_audit (audit_id INTEGER PRIMARY KEY AUTOINCREMENT, principal_id TEXT, tool TEXT, allowed INTEGER, reason TEXT, at_ms INTEGER)"
        )
        now_ms = int(time.time() * 1000)
        conn.execute(
            "INSERT INTO messages VALUES ('m1', 'dws', 'dm', '王测试电话13812345678邮箱foo@bar.com单号12345678901234', ?)",
            (now_ms,),
        )
        conn.execute(
            "INSERT INTO guard_audit(principal_id, tool, allowed, reason, at_ms) VALUES ('u1', 'mcp__erp__stock_draft', 0, 'group_denied 王测试', ?)",
            (now_ms,),
        )
        conn.commit()
    finally:
        conn.close()

    out_jsonl = tmp_path / "candidates.jsonl"
    summary = mod.sample_board_candidates(db_path, out_jsonl, limit=10, scrub_names_file=names_file)
    assert summary["count"] == 2
    rows = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines()]
    msg_row = next(r for r in rows if r["source"] == "board_message")
    assert "13812345678" not in msg_row["user_message"]
    assert "foo@bar.com" not in msg_row["user_message"]
    assert "王测试" not in msg_row["user_message"]
    assert "<PHONE>" in msg_row["user_message"]
    assert "<EMAIL>" in msg_row["user_message"]
    assert "<NUM_ID>" in msg_row["user_message"]
    assert "<PERSON_1>" in msg_row["user_message"]
    assert summary["message_count"] == 1
    assert summary["guard_denied_count"] == 1
    assert len(summary["top_denied_tools"]) == 1

    old_ms = int((time.time() - 15 * 86400) * 1000)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO messages VALUES ('m_old', 'dws', 'dm', '十五天前的旧消息', ?)",
            (old_ms,),
        )
        conn.commit()
    finally:
        conn.close()
    recent = mod.sample_board_candidates(db_path, tmp_path / "recent.jsonl", limit=10, since_days=7)
    assert recent["message_count"] == 1
