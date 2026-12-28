"""Unit tests for services.lan_share.sync_depts migrated to DingTalkOfficeClient."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from services.lan_share import sync_depts


@dataclass
class _FakeResult:
    ok: bool
    data: dict[str, Any]
    error_code: str = ""
    error: str = ""


class _FakeOfficeClient:
    def __init__(self, responses: dict[tuple[int, int], _FakeResult]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def request_oapi(self, method: str, path: str, *, payload: dict[str, Any] | None = None) -> _FakeResult:
        body = dict(payload or {})
        self.calls.append((method, path, body))
        key = (int(body["dept_id"]), int(body["cursor"]))
        return self._responses[key]


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def test_fetch_dept_users_paginates_via_request_oapi() -> None:
    client = _FakeOfficeClient(
        {
            (10, 0): _FakeResult(
                ok=True,
                data={
                    "errcode": 0,
                    "result": {
                        "list": [{"userid": "u1", "name": "张三"}, {"userid": "u2", "name": ""}],
                        "has_more": True,
                        "next_cursor": 100,
                    },
                },
            ),
            (10, 100): _FakeResult(
                ok=True,
                data={
                    "errcode": 0,
                    "result": {
                        "list": [{"userid": "u3", "name": "李四"}],
                        "has_more": False,
                    },
                },
            ),
        }
    )

    out = sync_depts.fetch_dept_users(client, {10})
    assert out == {10: {"u1": "张三", "u2": "u2", "u3": "李四"}}
    assert len(client.calls) == 2
    assert client.calls[0] == ("POST", "/topapi/user/listsimple", {"dept_id": 10, "cursor": 0, "size": 100})
    assert client.calls[1] == ("POST", "/topapi/user/listsimple", {"dept_id": 10, "cursor": 100, "size": 100})


def test_fetch_dept_users_raises_on_api_error() -> None:
    client = _FakeOfficeClient(
        {
            (20, 0): _FakeResult(ok=False, data={}, error_code="API_ERROR", error="errcode=60011: denied"),
        }
    )
    with pytest.raises(RuntimeError, match="dept 20.*denied"):
        sync_depts.fetch_dept_users(client, {20})


def test_sync_shares_merges_depts_preserves_manual_and_supports_dry_run(tmp_path: Path) -> None:
    shares_path = tmp_path / "lan-shares.json"
    env_path = tmp_path / "pilot-env.json"
    _write_json(env_path, {})

    initial = {
        "admins": ["adm1"],
        "shares": {
            "bom": {
                "allow_depts": [{"id": 10, "name": "研发"}, 20],
                "extra_users": {"ext1": "外协员"},
                "allow_users": {"manual1": "手工授权"},
                "dept_users": {"old1": "已离职", "u1": "张三"},
            },
            "manual_only": {
                "allow_users": {"m1": "固定成员"},
            },
        },
    }
    _write_json(shares_path, initial)

    client = _FakeOfficeClient(
        {
            (10, 0): _FakeResult(
                ok=True,
                data={"errcode": 0, "result": {"list": [{"userid": "u1", "name": "张三"}], "has_more": False}},
            ),
            (20, 0): _FakeResult(
                ok=True,
                data={"errcode": 0, "result": {"list": [{"userid": "u2", "name": "王五"}], "has_more": False}},
            ),
        }
    )

    dry = sync_depts.sync_shares(shares_path, env_path, dry_run=True, client=client)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert json.loads(shares_path.read_text(encoding="utf-8")) == initial

    real = sync_depts.sync_shares(shares_path, env_path, dry_run=False, client=client)
    assert real["ok"] is True
    assert real["dry_run"] is False

    updated = json.loads(shares_path.read_text(encoding="utf-8"))
    bom = updated["shares"]["bom"]
    assert bom["allow_users"] == {"manual1": "手工授权"}
    assert bom["dept_users"] == {
        "u1": "张三",
        "u2": "王五",
        "ext1": "外协员",
        "adm1": "管理员",
    }
    assert updated["shares"]["manual_only"]["allow_users"] == {"m1": "固定成员"}
    assert sorted(real["shares"]["bom"]["removed"]) == ["已离职(old1)"]


def test_build_office_client_missing_creds_raises(tmp_path: Path) -> None:
    env_path = tmp_path / "pilot-env.json"
    _write_json(env_path, {"OTHER_KEY": "1"})
    with pytest.raises(RuntimeError, match="Missing DingTalk appKey/appSecret"):
        sync_depts._build_office_client(env_path)


def test_build_office_client_accepts_env_fallbacks(tmp_path: Path) -> None:
    env_path = tmp_path / "pilot-env.json"
    _write_json(
        env_path,
        {
            "DWS_CLIENT_ID": "test-id",
            "DWS_CLIENT_SECRET": "test-secret",
        },
    )
    client = sync_depts._build_office_client(env_path)
    assert client.config.client_id == "test-id"
    assert client.config.client_secret == "test-secret"
    assert "test-secret" not in repr(client.config)
