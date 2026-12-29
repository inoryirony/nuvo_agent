"""Unit and regression tests for generic multi-distributor electronic component search & BOM cross-check."""

from __future__ import annotations

import concurrent.futures
import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from adapters.hardware import part_search as ps

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_digikey_token_cache() -> None:
    ps.clear_token_cache()


def _make_json_response(payload: Any, *, status: int = 200) -> ps.HttpResponse:
    return ps.HttpResponse(
        status=status,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"content-type": "application/json"},
    )


def _run_module_cli(
    args: list[str],
    *,
    stdin_payload: dict[str, Any] | None = None,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "MOUSER_API_KEY",
            "MOUSER_API_BASE",
            "DIGIKEY_CLIENT_ID",
            "DIGIKEY_CLIENT_SECRET",
            "DIGIKEY_API_BASE",
            "DIGIKEY_SANDBOX",
            "DIGIKEY_LOCALE_CURRENCY",
            "DIGIKEY_LOCALE_SITE",
            "LCSC_API_KEY",
            "LCSC_API_SECRET",
            "LCSC_API_BASE",
            "LCSC_PUBLIC_ENDPOINT",
            "LCSC_CURRENCY",
            "JLC_APP_ID",
            "JLC_ACCESS_KEY",
            "JLC_SECRET_KEY",
            "JLC_API_BASE",
            "PULSAR_PART_TIMEOUT_SEC",
        )
    }
    env["PYTHONPATH"] = str(REPO_ROOT)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-m", "adapters.hardware.part_search", *args],
        input=json.dumps(stdin_payload) if stdin_payload is not None else None,
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=15,
    )


# ---------------------------------------------------------------------------
# 1. --describe & --invoke stdin/stdout CLI protocol + unknown CLI flags
# ---------------------------------------------------------------------------


def test_cli_describe_contract() -> None:
    proc = _run_module_cli(["--describe"])
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert isinstance(data.get("tools"), list)
    names = [t["name"] for t in data["tools"]]
    assert names == ["part_provider_status", "part_search", "part_compare_bom"]
    for tool in data["tools"]:
        assert tool["action"] == tool["name"]
        assert isinstance(tool["description"], str) and tool["description"]
        assert isinstance(tool["inputSchema"], dict)
        assert tool["inputSchema"].get("type") == "object"


def test_cli_invoke_round_trip_with_and_without_flag() -> None:
    for argv in (["--invoke"], []):
        proc = _run_module_cli(
            argv,
            stdin_payload={
                "tool": "mcp__part_search__part_provider_status",
                "action": "part_provider_status",
                "service": "part_search",
                "arguments": {},
                "caller": {"principal": "user-1"},
            },
            env_overrides={"MOUSER_API_KEY": "super-secret-mouser-key-999"},
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["ok"] is True
        assert out["configured_providers"] == ["mouser"]
        assert out["unconfigured_providers"] == ["digikey", "lcsc"]
        assert "super-secret-mouser-key-999" not in proc.stdout
        assert "super-secret-mouser-key-999" not in proc.stderr


def test_cli_invoke_unknown_action_returns_error() -> None:
    proc = _run_module_cli(
        ["--invoke"],
        stdin_payload={"action": "nonexistent_tool", "arguments": {}},
    )
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["ok"] is False
    assert out["code"] == "UNKNOWN_ACTION"


def test_cli_rejects_unknown_flags_without_blocking_on_stdin() -> None:
    proc = _run_module_cli(["--bogus-flag"])
    assert proc.returncode == 2
    assert "unrecognized arguments" in proc.stderr.lower()


# ---------------------------------------------------------------------------
# 2. HTTP transport security: SSRF/scheme/loopback, redirect blocking, size cap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://api.mouser.com/parts",
        "http://api.mouser.com/api/v1/search/keyword",
        "https://127.0.0.1/api",
        "https://127.0.0.42:8443/api",
        "https://localhost/api",
        "https://sub.localhost/api",
        "https://[::1]/api",
        "https://169.254.169.254/latest/meta-data/",
        "https://0.0.0.0/api",
        "https://[::ffff:127.0.0.1]/api",
    ],
)
def test_validate_upstream_url_rejects_unsafe_schemes_and_hosts(bad_url: str) -> None:
    with pytest.raises(ps.ProviderError):
        ps.validate_upstream_url(bad_url)


@pytest.mark.parametrize(
    ("env_vars", "provider"),
    [
        ({"MOUSER_API_KEY": "k1", "MOUSER_API_BASE": "file:///etc/passwd"}, "mouser"),
        ({"MOUSER_API_KEY": "k1", "MOUSER_API_BASE": "https://127.0.0.1:8443"}, "mouser"),
        (
            {
                "DIGIKEY_CLIENT_ID": "id1",
                "DIGIKEY_CLIENT_SECRET": "sec1",
                "DIGIKEY_API_BASE": "https://169.254.169.254",
            },
            "digikey",
        ),
        (
            {"LCSC_API_KEY": "lk1", "LCSC_API_SECRET": "ls1", "LCSC_API_BASE": "http://ips.lcsc.com"},
            "lcsc",
        ),
        ({"LCSC_PUBLIC_ENDPOINT": "file:///etc/passwd"}, "lcsc"),
        ({"LCSC_PUBLIC_ENDPOINT": "https://[::1]/lcsc"}, "lcsc"),
    ],
)
def test_unsafe_configured_base_or_proxy_url_fails_loud_without_calling_transport(
    env_vars: dict[str, str],
    provider: str,
) -> None:
    called = False

    def _never_call(*args: Any, **kwargs: Any) -> ps.HttpResponse:
        nonlocal called
        called = True
        raise AssertionError("transport must not be called for blocked URL")

    res = ps.handle_part_search(
        {"query": "LM358", "providers": [provider]},
        env=env_vars,
        transport=_never_call,
    )
    assert called is False
    assert res["ok"] is False
    assert res["code"] == "ALL_PROVIDERS_FAILED"
    assert res["all_providers_failed"] is True
    assert res["provider_status"][provider]["status"] == "error"


def test_default_transport_blocks_redirects() -> None:
    handler = ps._NoRedirectHandler()
    req = urllib.request.Request("https://api.mouser.com/api/v1/search/keyword?apiKey=TOPSECRET123")
    with pytest.raises(ps.ProviderError) as exc_info:
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
    err_msg = str(exc_info.value)
    assert "redirect blocked" in err_msg.lower()
    assert "TOPSECRET123" not in err_msg


def test_default_transport_enforces_max_response_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResp:
        status = 200

        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def read(self, n: int = -1) -> bytes:
            return b"x" * (ps.MAX_RESPONSE_BYTES + 1 if n < 0 else n)

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 15.0) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(ps, "_build_https_opener", lambda ctx: _FakeOpener())
    with pytest.raises(ps.ProviderError) as exc_info:
        ps._default_http_transport(
            "GET",
            "https://api.mouser.com/api/v1/search/keyword?apiKey=SECRET999",
            {},
            None,
            5.0,
        )
    msg = str(exc_info.value)
    assert "exceeded max size" in msg.lower()
    assert "SECRET999" not in msg


def test_default_transport_redacts_urllib_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_key = "MOUSER_URLLIB_SECRET_4567"

    class _ErrOpener:
        def open(self, req: Any, timeout: float = 15.0) -> Any:
            raise urllib.error.HTTPError(
                req.full_url,
                403,
                "Forbidden",
                hdrs=None,
                fp=io.BytesIO(f"Forbidden for apiKey={secret_key}".encode()),
            )

    monkeypatch.setattr(ps, "_build_https_opener", lambda ctx: _ErrOpener())
    res = ps.handle_part_search(
        {"query": "LM358", "providers": ["mouser"]},
        env={"MOUSER_API_KEY": secret_key},
    )
    assert res["ok"] is False
    assert res["code"] == "ALL_PROVIDERS_FAILED"
    assert res["provider_status"]["mouser"]["status"] == "error"
    serialized = json.dumps(res)
    assert secret_key not in serialized
    assert "403" in res["provider_status"]["mouser"]["error"]


def test_empty_200_json_body_fails_loud() -> None:
    def _empty_transport(*args: Any, **kwargs: Any) -> ps.HttpResponse:
        return ps.HttpResponse(status=200, body=b"   ")

    res = ps.handle_part_search(
        {"query": "LM358", "providers": ["mouser"]},
        env={"MOUSER_API_KEY": "mk-empty"},
        transport=_empty_transport,
    )
    assert res["ok"] is False
    assert res["code"] == "ALL_PROVIDERS_FAILED"
    assert "empty response body" in res["provider_status"]["mouser"]["error"].lower()


# ---------------------------------------------------------------------------
# 3. Secret redaction (userinfo without query, quote_plus)
# ---------------------------------------------------------------------------


def test_sanitize_url_strips_userinfo_even_without_query() -> None:
    cleaned = ps.sanitize_url("https://alice:super_secret_pw@api.example.com:8443/v1/parts")
    assert cleaned == "https://api.example.com:8443/v1/parts"
    assert "alice" not in cleaned
    assert "super_secret_pw" not in cleaned


def test_redact_secrets_scrubs_quote_plus_and_userinfo() -> None:
    sec = "key with spaces+plus/slash"
    raw = (
        f"Failed https://u:p@host/path?x={ps.urllib.parse.quote_plus(sec)} "
        f"raw={sec}"
    )
    redacted = ps.redact_secrets(raw, [sec])
    assert sec not in redacted
    assert ps.urllib.parse.quote_plus(sec) not in redacted
    assert "u:p@" not in redacted


# ---------------------------------------------------------------------------
# 4. Price, Stock, Lifecycle, RoHS parser regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_price", "default_cur", "expected_val", "expected_cur"),
    [
        ("-$5.00", "USD", None, "USD"),
        ("-1.50", "USD", None, "USD"),
        ("$0.00", "USD", None, "USD"),
        (0, "USD", None, "USD"),
        (0.0, "USD", None, "USD"),
        (float("nan"), "USD", None, "USD"),
        (float("inf"), "USD", None, "USD"),
        ("$.05", "USD", 0.05, "USD"),
        (".12", "USD", 0.12, "USD"),
        ("0,45 €", "USD", 0.45, "EUR"),
        ("€1.234,56", "USD", 1234.56, "EUR"),
        ("$1,234.56", "USD", 1234.56, "USD"),
        ("CA$4.20", "USD", 4.2, "CAD"),
        ("AU$4.20", "USD", 4.2, "AUD"),
        ("HK$30.00", "USD", 30.0, "HKD"),
        ("SG$5.50", "USD", 5.5, "SGD"),
        ("NT$120", "USD", 120.0, "TWD"),
        ("US$4.25", "EUR", 4.25, "USD"),
    ],
)
def test_parse_price_edge_cases(
    raw_price: Any,
    default_cur: str,
    expected_val: float | None,
    expected_cur: str,
) -> None:
    val, cur = ps._parse_price(raw_price, default_currency=default_cur)
    assert cur == expected_cur
    if expected_val is None:
        assert val is None
    else:
        assert val == pytest.approx(expected_val)


@pytest.mark.parametrize(
    ("raw_stock", "expected"),
    [
        ("1,234 In Stock", 1234),
        ("In Stock: 5,000", 5000),
        ("1,234 In Stock (500 On Order)", 1234),
        ("Not In Stock - 12 Weeks", 0),
        ("Not In Stock (500 On Order)", 0),
        ("12 Weeks", 0),
        ("0 On Order", 0),
        ("500 On Order", 0),
        (float("inf"), 0),
        (float("nan"), 0),
        (-50, 0),
        ("12500", 12500),
    ],
)
def test_parse_int_stock_edge_cases(raw_stock: Any, expected: int) -> None:
    assert ps._parse_int_stock(raw_stock) == expected


@pytest.mark.parametrize(
    ("raw_status", "expected_norm", "expected_risk"),
    [
        ("Active", "Active", False),
        ("Inactive", "Unknown", False),
        ("Not Active", "Unknown", False),
        ("Abnormal", "Unknown", False),
        ("Pre-Production", "Unknown", False),
        ("Obsolete", "Obsolete", True),
        ("Scheduled for Obsolescence", "Obsolete", True),
        ("End of Life", "Obsolete", True),
        ("EOL", "Obsolete", True),
        ("Discontinued", "Obsolete", True),
        ("停产", "Obsolete", True),
        ("已停产", "Obsolete", True),
        ("NRND", "NRND", True),
        ("Not Recommended for New Designs", "NRND", True),
        ("Last Time Buy", "NRND", True),
        ("LTB", "NRND", True),
        ("不推荐", "NRND", True),
    ],
)
def test_lifecycle_normalization_and_risk_flags(
    raw_status: str, expected_norm: str, expected_risk: bool
) -> None:
    norm = ps.normalize_lifecycle(raw_status)
    assert norm == expected_norm
    is_risk_raw, _ = ps.assess_lifecycle_risk(raw_status)
    is_risk_norm, _ = ps.assess_lifecycle_risk(norm)
    assert is_risk_raw is expected_risk
    assert is_risk_norm is expected_risk


@pytest.mark.parametrize(
    ("raw_rohs", "expected"),
    [
        ("RoHS Compliant", "Compliant"),
        ("ROHS3 Compliant", "Compliant"),
        ("ROHS", "Compliant"),
        ("Non-Compliant", "Non-Compliant"),
        ("Non-RoHS", "Non-Compliant"),
        ("Not RoHS Compliant", "Non-Compliant"),
        ("RoHS Not Applicable", "Unknown"),
        ("RoHS Status Unknown", "Unknown"),
        ("Exempt", "Unknown"),
        ("RoHS Compliant by Exemption", "Unknown"),
    ],
)
def test_rohs_normalization_edge_cases(raw_rohs: str, expected: str) -> None:
    assert ps.normalize_rohs(raw_rohs) == expected


# ---------------------------------------------------------------------------
# 5. part_provider_status diagnostics & zero-key graceful behavior
# ---------------------------------------------------------------------------


def test_provider_status_unconfigured_and_configured_never_leaks_secrets() -> None:
    empty_res = ps.handle_provider_status(env={})
    assert empty_res["ok"] is True
    assert empty_res["configured_providers"] == []
    assert empty_res["unconfigured_providers"] == ["mouser", "digikey", "lcsc"]
    assert empty_res["providers"]["mouser"]["mode"] == "unconfigured"
    assert empty_res["providers"]["lcsc"]["mode"] == "unconfigured"

    proxy_res = ps.handle_provider_status(
        env={"LCSC_PUBLIC_ENDPOINT": "https://parts-proxy.example.com/lcsc/search"}
    )
    assert proxy_res["providers"]["lcsc"]["configured"] is True
    assert proxy_res["providers"]["lcsc"]["mode"] == "proxy_endpoint"

    secret_env = {
        "MOUSER_API_KEY": "mk_live_TOPSECRET_1234",
        "DIGIKEY_CLIENT_ID": "dk_id_SECRET_5678",
        "DIGIKEY_CLIENT_SECRET": "dk_sec_SECRET_9012",
        "LCSC_API_KEY": "lcsc_key_SECRET_3456",
        "LCSC_API_SECRET": "lcsc_sec_SECRET_7890",
        "PULSAR_PART_TIMEOUT_SEC": "22",
    }
    full_res = ps.handle_provider_status(env=secret_env)
    assert full_res["configured_providers"] == ["mouser", "digikey", "lcsc"]
    assert full_res["timeout_sec"] == 22.0
    serialized = json.dumps(full_res)
    for sec_val in secret_env.values():
        if sec_val != "22":
            assert sec_val not in serialized


def test_zero_key_graceful_part_search_and_compare_bom() -> None:
    res = ps.handle_part_search({"query": "TPA3255DDVR"}, env={})
    assert res["ok"] is True
    assert res["configured_providers"] == []
    assert res["all_providers_failed"] is False
    assert res["results"] == []
    assert any("No distributor API keys configured" in w for w in res["warnings"])

    bom = ps.handle_compare_bom(
        {"items": [{"ref": "U1", "query": "TPA3255DDVR", "qty": 100}]},
        env={},
    )
    assert bom["ok"] is True
    assert bom["configured_providers"] == []
    assert bom["items"][0]["status"] == "unconfigured"


# ---------------------------------------------------------------------------
# 6. Mouser adapter & redaction
# ---------------------------------------------------------------------------


def test_mouser_keyword_and_partnumber_parsing() -> None:
    captured: list[tuple[str, str, dict[str, Any]]] = []

    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        captured.append((method, url, json.loads((body or b"{}").decode("utf-8"))))
        return _make_json_response(
            {
                "Errors": [],
                "SearchResults": {
                    "NumberOfResult": 2,
                    "Parts": [
                        {
                            "ManufacturerPartNumber": "TPA3255DDVR",
                            "Manufacturer": "Texas Instruments",
                            "MouserPartNumber": "595-TPA3255DDVR",
                            "Description": "Class-D Audio Amplifier",
                            "Category": "Audio Amplifiers",
                            "Availability": "1,234 In Stock",
                            "AvailabilityInStock": "",
                            "Min": "1",
                            "LifecycleStatus": "Active",
                            "ROHSStatus": "RoHS Compliant",
                            "DataSheetUrl": "https://www.ti.com/lit/ds/symlink/tpa3255.pdf",
                            "ProductDetailUrl": "https://www.mouser.com/ProductDetail/595-TPA3255DDVR",
                            "ProductAttributes": [
                                {"AttributeName": "Package / Case", "AttributeValue": "HTSSOP-44"},
                            ],
                            "PriceBreaks": [
                                {"Quantity": 1, "Price": "$6.45", "Currency": "USD"},
                                {"Quantity": 100, "Price": "$4.25", "Currency": "USD"},
                            ],
                        },
                        {
                            "ManufacturerPartNumber": "TPA3255OLD",
                            "Manufacturer": "Texas Instruments",
                            "MouserPartNumber": "595-TPA3255OLD",
                            "Availability": "Not In Stock - 12 Weeks",
                            "Min": "10",
                            "LifecycleStatus": "Not Recommended for New Designs",
                            "ROHSStatus": "Non-RoHS",
                            "PriceBreaks": [{"Quantity": 10, "Price": "$0.00", "Currency": "USD"}],
                        },
                    ],
                },
            }
        )

    env = {"MOUSER_API_KEY": "mouser-live-secret-abc"}
    kw_res = ps.handle_part_search(
        {"query": "TPA3255", "providers": ["mouser"], "limit": 5},
        env=env,
        transport=_transport,
    )
    assert kw_res["ok"] is True
    assert kw_res["result_count"] == 2
    assert kw_res["results"][0]["stock"] == 1234
    assert kw_res["results"][1]["stock"] == 0
    # $0.00 price break must be treated as unpriced (filtered out)
    assert kw_res["results"][1]["price_breaks"] == []
    assert kw_res["results"][1]["rohs"] == "Non-Compliant"

    pn_res = ps.handle_part_search(
        {"query": "TPA3255DDVR", "providers": ["mouser"], "search_type": "partnumber", "in_stock_only": True},
        env=env,
        transport=_transport,
    )
    assert "/api/v1/search/partnumber?" in captured[1][1]
    assert pn_res["result_count"] == 1


@pytest.mark.parametrize("status_code", [403, 500])
def test_mouser_redacts_apikey_and_returns_all_providers_failed(status_code: int) -> None:
    secret_key = "MOUSER_SUPER_SECRET_KEY_XYZ987"

    def _err_transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        return ps.HttpResponse(
            status=status_code,
            body=f"Upstream rejected {url} key={secret_key}".encode(),
        )

    res = ps.handle_part_search(
        {"query": "TPA3255", "providers": ["mouser"]},
        env={"MOUSER_API_KEY": secret_key},
        transport=_err_transport,
    )
    assert res["ok"] is False
    assert res["code"] == "ALL_PROVIDERS_FAILED"
    assert res["all_providers_failed"] is True
    assert res["provider_status"]["mouser"]["status"] == "error"
    assert secret_key not in json.dumps(res)


# ---------------------------------------------------------------------------
# 7. DigiKey adapter: variation stock, partnumber path, concurrent token dedup, expires_in=0
# ---------------------------------------------------------------------------


def test_digikey_variation_stock_partnumber_and_token_caching() -> None:
    calls: list[tuple[str, str]] = []

    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        calls.append((method, url))
        if url.endswith("/v1/oauth2/token"):
            return _make_json_response({"access_token": "dk-tok-live-111", "expires_in": 600})
        if "/productdetails" in url:
            return _make_json_response(
                {
                    "SearchLocaleUsed": {"Site": "US", "Currency": "USD"},
                    "Product": {
                        "ManufacturerProductNumber": "TPA3255DDVR",
                        "Manufacturer": {"Name": "Texas Instruments"},
                        "QuantityAvailable": 8400,
                        "ProductStatus": {"Status": "Active"},
                        "Classifications": {"RohsStatus": "ROHS3 Compliant"},
                        "ProductVariations": [
                            {
                                "DigiKeyProductNumber": "296-TPA3255DDVRTR-ND",
                                "MinimumOrderQuantity": 2000,
                                "QuantityAvailableforPackageType": 8000,
                                "StandardPricing": [{"BreakQuantity": 2000, "UnitPrice": 3.20}],
                            },
                            {
                                "DigiKeyProductNumber": "296-TPA3255DDVRCT-ND",
                                "MinimumOrderQuantity": 1,
                                "QuantityAvailableforPackageType": 400,
                                "StandardPricing": [
                                    {"BreakQuantity": 1, "UnitPrice": 6.10},
                                    {"BreakQuantity": 100, "UnitPrice": 3.95},
                                ],
                            },
                        ],
                    },
                }
            )
        raise AssertionError(f"unexpected url: {url}")

    env = {
        "DIGIKEY_CLIENT_ID": "dk-client-id-1",
        "DIGIKEY_CLIENT_SECRET": "dk-client-secret-1",
        "DIGIKEY_SANDBOX": "1",
    }
    res1 = ps.handle_part_search(
        {"query": "TPA3255DDVR", "providers": ["digikey"], "search_type": "partnumber"},
        env=env,
        transport=_transport,
    )
    res2 = ps.handle_part_search(
        {"query": "TPA3255DDVR", "providers": ["digikey"], "search_type": "partnumber"},
        env=env,
        transport=_transport,
    )
    assert res1["ok"] is True and res2["ok"] is True
    hit = res1["results"][0]
    assert hit["distributor_sku"] == "296-TPA3255DDVRCT-ND"
    # Variation-level QuantityAvailableforPackageType (400) preferred over product-wide 8400
    assert hit["stock"] == 400
    assert len([c for c in calls if "/v1/oauth2/token" in c[1]]) == 1
    assert any("/products/v4/search/TPA3255DDVR/productdetails" in c[1] for c in calls)


def test_digikey_concurrent_token_refresh_dedup_and_expires_in_zero() -> None:
    token_post_count = 0
    count_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def _concurrent_transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        nonlocal token_post_count
        if url.endswith("/v1/oauth2/token"):
            time.sleep(0.05)
            with count_lock:
                token_post_count += 1
                n = token_post_count
            return _make_json_response({"access_token": f"tok-{n}", "expires_in": 600})
        return _make_json_response(
            {
                "Products": [
                    {
                        "ManufacturerProductNumber": "NE555P",
                        "Manufacturer": {"Name": "TI"},
                        "QuantityAvailable": 100,
                        "ProductStatus": {"Status": "Active"},
                        "ProductVariations": [
                            {
                                "DigiKeyProductNumber": "296-NE555P-ND",
                                "MinimumOrderQuantity": 1,
                                "QuantityAvailableforPackageType": 100,
                                "StandardPricing": [{"BreakQuantity": 1, "UnitPrice": 0.5}],
                            }
                        ],
                    }
                ]
            }
        )

    env = {"DIGIKEY_CLIENT_ID": "cid-conc", "DIGIKEY_CLIENT_SECRET": "csec-conc"}

    def _worker() -> dict[str, Any]:
        barrier.wait()
        return ps.handle_part_search(
            {"query": "NE555P", "providers": ["digikey"]},
            env=env,
            transport=_concurrent_transport,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result() for f in [pool.submit(_worker) for _ in range(4)]]
    assert all(r["ok"] is True for r in results)
    # Double-checked per-key lock ensures only ONE token POST despite 4 simultaneous threads!
    assert token_post_count == 1

    # expires_in=0 must NOT be cached
    ps.clear_token_cache()
    zero_calls = 0

    def _zero_exp_transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        nonlocal zero_calls
        if url.endswith("/v1/oauth2/token"):
            zero_calls += 1
            return _make_json_response({"access_token": f"short-{zero_calls}", "expires_in": 0})
        return _make_json_response({"Products": []})

    ps.handle_part_search({"query": "NE555P", "providers": ["digikey"]}, env=env, transport=_zero_exp_transport)
    ps.handle_part_search({"query": "NE555P", "providers": ["digikey"]}, env=env, transport=_zero_exp_transport)
    assert zero_calls == 2


# ---------------------------------------------------------------------------
# 8. LCSC adapter: error codes, empty usdPrice fallback, LCSC_CURRENCY, MOQ preference
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "err_payload",
    [
        {"code": "500", "msg": "internal server error"},
        {"code": 1001, "message": "rate limit exceeded"},
        {"code": 200, "success": False, "msg": "signature mismatch"},
    ],
)
def test_lcsc_fails_loud_on_non_ok_code_or_success_false(err_payload: dict[str, Any]) -> None:
    res = ps.handle_part_search(
        {"query": "STM32F103C8T6", "providers": ["lcsc"]},
        env={"LCSC_API_KEY": "lk", "LCSC_API_SECRET": "ls"},
        transport=lambda *a, **kw: _make_json_response(err_payload),
    )
    assert res["ok"] is False
    assert res["code"] == "ALL_PROVIDERS_FAILED"
    assert res["provider_status"]["lcsc"]["status"] == "error"


def test_lcsc_empty_usd_fallback_currency_and_moq_preference() -> None:
    def _transport(*args: Any, **kwargs: Any) -> ps.HttpResponse:
        return _make_json_response(
            {
                "code": 200,
                "result": {
                    "productList": [
                        {
                            "productCode": "C8734",
                            "productModel": "STM32F103C8T6",
                            "brandNameEn": "ST",
                            "stockNumber": 5000,
                            "minBuyNumber": 5,
                            "minPacketNumber": 50,
                            "isOnSale": True,
                            "rohs": "ROHS",
                            "productPriceList": [
                                {"ladder": 5, "usdPrice": "", "cnyPrice": "12.50"},
                                {"ladder": 50, "usdPrice": "1.60", "cnyPrice": "10.80"},
                            ],
                        }
                    ]
                },
            }
        )

    # Default (USD): empty usdPrice="" falls back to cnyPrice; minBuyNumber (5) beats minPacketNumber (50)
    res_usd = ps.handle_part_search(
        {"query": "STM32F103C8T6", "providers": ["lcsc"]},
        env={"LCSC_API_KEY": "lk", "LCSC_API_SECRET": "ls"},
        transport=_transport,
    )
    hit = res_usd["results"][0]
    assert hit["moq"] == 5
    assert hit["price_breaks"] == [
        {"qty": 5, "unit_price": 12.5, "currency": "CNY"},
        {"qty": 50, "unit_price": 1.6, "currency": "USD"},
    ]

    # Explicit LCSC_CURRENCY=CNY prefers cnyPrice even when usdPrice is present
    res_cny = ps.handle_part_search(
        {"query": "STM32F103C8T6", "providers": ["lcsc"]},
        env={"LCSC_API_KEY": "lk", "LCSC_API_SECRET": "ls", "LCSC_CURRENCY": "CNY"},
        transport=_transport,
    )
    assert res_cny["results"][0]["price_breaks"] == [
        {"qty": 5, "unit_price": 12.5, "currency": "CNY"},
        {"qty": 50, "unit_price": 10.8, "currency": "CNY"},
    ]


# ---------------------------------------------------------------------------
# 9. BOM selection regressions: MPN relevance, $0.00 unpriced, cross-currency,
#    provider_error vs unmatched, query deduplication
# ---------------------------------------------------------------------------


def test_bom_mpn_relevance_beats_cheaper_unrelated_hit_and_ignores_zero_price() -> None:
    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        return _make_json_response(
            {
                "SearchResults": {
                    "Parts": [
                        # Unrelated $0.10 pin header must NOT beat exact $6.00 MCU
                        {
                            "ManufacturerPartNumber": "HDR-2X5-2.54",
                            "Manufacturer": "Generic",
                            "MouserPartNumber": "001-HDR",
                            "AvailabilityInStock": "50000",
                            "Min": "1",
                            "LifecycleStatus": "Active",
                            "PriceBreaks": [{"Quantity": 1, "Price": "$0.10", "Currency": "USD"}],
                        },
                        # Exact MPN but $0.00 call-for-quote -> treated as unpriced, loses to priced exact MPN
                        {
                            "ManufacturerPartNumber": "STM32F407VGT6",
                            "Manufacturer": "ST",
                            "MouserPartNumber": "511-CFQ",
                            "AvailabilityInStock": "1000",
                            "Min": "1",
                            "LifecycleStatus": "Active",
                            "PriceBreaks": [{"Quantity": 1, "Price": "$0.00", "Currency": "USD"}],
                        },
                        # Exact MPN with normalized hyphen difference, priced $6.00
                        {
                            "ManufacturerPartNumber": "STM32F407-VGT6",
                            "Manufacturer": "ST",
                            "MouserPartNumber": "511-STM32F407VGT6",
                            "AvailabilityInStock": "1000",
                            "Min": "1",
                            "LifecycleStatus": "Active",
                            "PriceBreaks": [{"Quantity": 1, "Price": "$6.00", "Currency": "USD"}],
                        },
                    ]
                }
            }
        )

    res = ps.handle_compare_bom(
        {"items": [{"ref": "U1", "query": "STM32F407VGT6", "qty": 10}], "providers": ["mouser"]},
        env={"MOUSER_API_KEY": "mk-rel"},
        transport=_transport,
    )
    assert res["ok"] is True
    sel = res["items"][0]["selected"]
    assert sel["distributor_sku"] == "511-STM32F407VGT6"
    assert sel["unit_price_at_qty"] == 6.0


def test_bom_cross_currency_does_not_falsely_compare_usd_vs_cny_and_exposes_best_by_currency() -> None:
    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        if "api.mouser.com" in url:
            return _make_json_response(
                {
                    "SearchResults": {
                        "Parts": [
                            {
                                "ManufacturerPartNumber": "STM32F103C8T6",
                                "Manufacturer": "ST",
                                "MouserPartNumber": "511-STM32F103C8T6",
                                "AvailabilityInStock": "200",
                                "Min": "1",
                                "LifecycleStatus": "Active",
                                "PriceBreaks": [{"Quantity": 1, "Price": "$5.00", "Currency": "USD"}],
                            }
                        ]
                    }
                }
            )
        if "ips.lcsc.com" in url:
            return _make_json_response(
                {
                    "code": 200,
                    "result": {
                        "productList": [
                            {
                                "productCode": "C8734",
                                "productModel": "STM32F103C8T6",
                                "brandNameEn": "ST",
                                "stockNumber": 5000,
                                "minBuyNumber": 1,
                                "isOnSale": True,
                                "productPriceList": [{"ladder": 1, "cnyPrice": "12.00"}],
                            }
                        ]
                    },
                }
            )
        raise AssertionError(url)

    env = {"MOUSER_API_KEY": "mk-fx", "LCSC_API_KEY": "lk-fx", "LCSC_API_SECRET": "ls-fx"}
    # No target_currency: USD $5.00 must NOT falsely beat CNY ¥12.00 by raw number (5 < 12)!
    # Both share exact MPN + in-stock active; tie breaks by higher stock (LCSC 5000 > Mouser 200)
    # and best_by_currency exposes both currencies.
    res_no_pref = ps.handle_compare_bom(
        {"items": [{"ref": "U1", "query": "STM32F103C8T6", "qty": 10}], "providers": ["mouser", "lcsc"]},
        env=env,
        transport=_transport,
    )
    item = res_no_pref["items"][0]
    assert item["multi_currency_candidates"] is True
    assert set(item["best_by_currency"].keys()) == {"USD", "CNY"}
    assert item["selected"]["currency"] == "CNY"

    # Explicit target_currency="USD" selects USD winner
    res_usd_pref = ps.handle_compare_bom(
        {
            "items": [
                {"ref": "U1", "query": "STM32F103C8T6", "qty": 10, "target_currency": "USD"},
            ],
            "providers": ["mouser", "lcsc"],
        },
        env=env,
        transport=_transport,
    )
    assert res_usd_pref["items"][0]["selected"]["currency"] == "USD"


def test_bom_distinguishes_provider_error_vs_unmatched_and_deduplicates_queries() -> None:
    call_log: list[str] = []

    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        kw = json.loads((body or b"{}").decode("utf-8"))["SearchByKeywordRequest"]["keyword"]
        call_log.append(kw)
        if kw == "BROKEN-PART":
            return ps.HttpResponse(status=502, body=b"bad gateway")
        if kw == "NO-HIT-PART":
            return _make_json_response({"SearchResults": {"Parts": []}})
        return _make_json_response(
            {
                "SearchResults": {
                    "Parts": [
                        {
                            "ManufacturerPartNumber": kw,
                            "Manufacturer": "Yageo",
                            "MouserPartNumber": f"603-{kw}",
                            "AvailabilityInStock": "10000",
                            "Min": "1",
                            "LifecycleStatus": "Active",
                            "PriceBreaks": [{"Quantity": 1, "Price": "$0.02", "Currency": "USD"}],
                        }
                    ]
                }
            }
        )

    res = ps.handle_compare_bom(
        {
            "items": [
                {"ref": "R1", "query": "RC0603FR-0710KL", "qty": 100},
                {"ref": "R2", "query": "RC0603FR-0710KL", "qty": 250},  # duplicate query!
                {"ref": "U1", "query": "NO-HIT-PART", "qty": 10},
                {"ref": "U2", "query": "BROKEN-PART", "qty": 10},
            ],
            "providers": ["mouser"],
        },
        env={"MOUSER_API_KEY": "mk-dedup"},
        transport=_transport,
    )
    # 4 BOM rows, 3 unique queries -> RC0603FR-0710KL fetched ONCE
    assert call_log.count("RC0603FR-0710KL") == 1
    assert len(call_log) == 3

    assert res["ok"] is True
    by_ref = {it["ref"]: it for it in res["items"]}
    assert by_ref["R1"]["status"] == "ok"
    assert by_ref["R2"]["status"] == "ok"
    assert by_ref["U1"]["status"] == "unmatched"
    assert by_ref["U1"]["risk_reasons"] == ["no_match"]
    assert by_ref["U2"]["status"] == "provider_error"
    assert by_ref["U2"]["risk_reasons"] == ["provider_error"]

    # Real aggregated provider_status (2 ok queries, 1 error query -> partial_error)
    mstat = res["provider_status"]["mouser"]
    assert mstat["status"] == "partial_error"
    assert mstat["ok_queries"] == 2
    assert mstat["error_queries"] == 1
    assert "502" in mstat["last_error"]
    assert res["summary"]["unmatched_items"] == 1
    assert res["summary"]["provider_error_items"] == 1


# ---------------------------------------------------------------------------
# 10. Input validation & ToolGatewayServer.from_dict integration
# ---------------------------------------------------------------------------


def test_input_validation_part_search_and_bom() -> None:
    assert ps.handle_part_search({"query": "   "}, env={})["code"] == "INVALID_ARG"
    assert ps.handle_part_search({"query": "LM358", "providers": ["arrow"]}, env={})["code"] == "INVALID_ARG"
    assert ps.handle_part_search({"query": "LM358", "limit": 0}, env={})["code"] == "INVALID_ARG"
    assert ps.handle_part_search({"query": "LM358", "limit": True}, env={})["code"] == "INVALID_ARG"
    assert ps.handle_part_search({"query": "LM358", "search_type": "fuzzy"}, env={})["code"] == "INVALID_ARG"

    assert ps.handle_compare_bom({"items": []}, env={})["code"] == "INVALID_ARG"
    too_many = [{"ref": f"R{i}", "query": "RC0603", "qty": 10} for i in range(31)]
    assert ps.handle_compare_bom({"items": too_many}, env={})["code"] == "INVALID_ARG"
    assert (
        ps.handle_compare_bom(
            {"items": [{"ref": "U1", "query": "LM358", "qty": 10, "target_unit_price": float("nan")}]},
            env={},
        )["code"]
        == "INVALID_ARG"
    )
    assert (
        ps.handle_compare_bom(
            {"items": [{"ref": "U1", "query": "LM358", "qty": 10, "target_unit_price": float("inf")}]},
            env={},
        )["code"]
        == "INVALID_ARG"
    )
    # Direct guard on _compute_price_at_qty(qty <= 0)
    up, ext, cur, warn, _ = ps._compute_price_at_qty([{"qty": 1, "unit_price": 1.0, "currency": "USD"}], 0, 1)
    assert up is None and ext is None and cur is None and warn is True


def test_tool_gateway_server_from_dict_exec_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    ToolGatewayServer = pytest.importorskip("workflows.aide.tool_gateway").ToolGatewayServer

    monkeypatch.setenv("TEST_MOUSER_KEY_FOR_GW", "gw-secret-mouser-value-777")
    gw = ToolGatewayServer.from_dict(
        {
            "signing_key": "test-signing-key",
            "services": {
                "part_search": {
                    "kind": "exec",
                    "lock": "part_search",
                    "command": [sys.executable, "-X", "utf8", str(REPO_ROOT / "adapters" / "hardware" / "part_search.py")],
                    "cwd": str(REPO_ROOT),
                    "timeout_sec": 15,
                    "env": {
                        "MOUSER_API_KEY": "env:TEST_MOUSER_KEY_FOR_GW",
                    },
                }
            },
        },
        base_dir=REPO_ROOT,
    )
    svc = gw.services["part_search"]
    assert [t.public_name for t in svc.tools] == [
        "part_provider_status",
        "part_search",
        "part_compare_bom",
    ]
    assert "MOUSER_API_KEY" in svc.secret_env_keys

    status_tool = next(t for t in svc.tools if t.public_name == "part_provider_status")
    status_code, resp_text, is_err = gw._invoke_exec_tool(
        svc,
        status_tool,
        {},
        {"principal": "tester"},
    )
    assert status_code == 200
    assert is_err is False
    parsed = json.loads(resp_text)
    assert parsed["ok"] is True
    assert parsed["configured_providers"] == ["mouser"]
    assert "gw-secret-mouser-value-777" not in resp_text


def test_digikey_401_concurrent_rotation_and_partnumber_404_fallback() -> None:
    token_posts = 0
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        nonlocal token_posts
        if url.endswith("/v1/oauth2/token"):
            time.sleep(0.03)
            with lock:
                token_posts += 1
                n = token_posts
            return _make_json_response({"access_token": f"rot-tok-{n}", "expires_in": 600})
        if headers.get("Authorization") == "Bearer rot-tok-1":
            barrier.wait()
            return ps.HttpResponse(status=401, body=b'{"detail":"expired"}')
        if "/productdetails" in url:
            return ps.HttpResponse(status=404, body=b'{"detail":"not found"}')
        return _make_json_response(
            {
                "Products": [
                    {
                        "ManufacturerProductNumber": "LM358DR",
                        "Manufacturer": {"Name": "TI"},
                        "QuantityAvailable": 500,
                        "ProductStatus": {"Status": "Active"},
                        "ProductVariations": [
                            {
                                "DigiKeyProductNumber": "296-LM358DR-ND",
                                "MinimumOrderQuantity": 1,
                                "QuantityAvailableforPackageType": 250,
                                "StandardPricing": [{"BreakQuantity": 1, "UnitPrice": 0.25}],
                            }
                        ],
                    }
                ]
            }
        )

    env = {"DIGIKEY_CLIENT_ID": "cid-401", "DIGIKEY_CLIENT_SECRET": "csec-401"}
    # Seed initial token rot-tok-1 so both threads hit 401 simultaneously
    dk = ps._ADAPTERS["digikey"]
    assert isinstance(dk, ps.DigiKeyAdapter)
    dk._get_access_token(
        base_url="https://api.digikey.com",
        client_id="cid-401",
        client_secret="csec-401",
        transport=_transport,
        timeout_sec=5.0,
        env_secrets=[],
    )
    assert token_posts == 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(
                ps.handle_part_search,
                {"query": "LM358DR", "providers": ["digikey"], "search_type": "partnumber"},
                env=env,
                transport=_transport,
            )
            for _ in range(2)
        ]
        results = [f.result() for f in futs]

    assert all(r["ok"] is True and r["result_count"] == 1 for r in results)
    assert all(r["results"][0]["stock"] == 250 for r in results)
    # Initial token (1) + ONE shared refresh after concurrent 401s (2)
    assert token_posts == 2


def test_partial_provider_failure_keeps_healthy_provider_and_all_bom_failed_returns_error() -> None:
    def _mixed_transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        if "api.mouser.com" in url:
            return ps.HttpResponse(status=503, body=b"service unavailable")
        return _make_json_response(
            {
                "code": 200,
                "result": {
                    "productList": [
                        {
                            "productCode": "C1234",
                            "productModel": "LM358DR",
                            "brandNameEn": "TI",
                            "stockNumber": 300,
                            "minBuyNumber": 1,
                            "isOnSale": True,
                            "productPriceList": [{"ladder": 1, "usdPrice": "0.18"}],
                        }
                    ]
                },
            }
        )

    res = ps.handle_part_search(
        {"query": "LM358DR", "providers": ["mouser", "lcsc"]},
        env={"MOUSER_API_KEY": "mk", "LCSC_API_KEY": "lk", "LCSC_API_SECRET": "ls"},
        transport=_mixed_transport,
    )
    assert res["ok"] is True
    assert res["all_providers_failed"] is False
    assert res["provider_status"]["mouser"]["status"] == "error"
    assert res["provider_status"]["lcsc"]["status"] == "ok"
    assert res["result_count"] == 1

    all_err_bom = ps.handle_compare_bom(
        {"items": [{"ref": "U1", "query": "LM358DR", "qty": 10}], "providers": ["mouser"]},
        env={"MOUSER_API_KEY": "mk"},
        transport=lambda *a, **kw: ps.HttpResponse(status=503, body=b"down"),
    )
    assert all_err_bom["ok"] is False
    assert all_err_bom["code"] == "ALL_PROVIDERS_FAILED"
    assert all_err_bom["all_providers_failed"] is True
    assert all_err_bom["items"][0]["status"] == "provider_error"
    assert all_err_bom["provider_status"]["mouser"]["status"] == "error"


def test_part_search_compat_bool_and_no_redirect_guard() -> None:
    """Verify _compat strict redirect block and RoHS boolean coercion."""
    import io
    import urllib.error
    import urllib.request

    from adapters import _tool_compat as _compat

    handler = _compat.NoRedirectHandler()
    req = urllib.request.Request("https://api.example.test/search")
    assert handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "https://evil.example/leak") is None

    err_handler = _compat.NoRedirectHandler(
        error_factory=lambda r, fp, code, msg, hdrs, url: urllib.error.HTTPError(
            r.full_url, code, msg, hdrs, fp
        )
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        err_handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "https://evil.example/leak")
    assert exc_info.value.code == 302
    assert exc_info.value.url == "https://api.example.test/search"

    assert _compat.parse_bool("true", default=False) is True
    assert _compat.parse_bool("false", default=True) is False
    unconf = ps.handle_part_search({"query": "LM358", "providers": ["mouser"]}, env={})
    assert unconf["ok"] is True
    assert unconf["provider_status"]["mouser"]["status"] == "unconfigured"


# ---------------------------------------------------------------------------
# JLC Open Platform (JOP) domestic LCSC mode tests
# ---------------------------------------------------------------------------


def test_lcsc_jop_status_and_partial_or_invalid_config() -> None:
    full_env = {
        "JLC_APP_ID": "100000000000000001",
        "JLC_ACCESS_KEY": "ak-dummy-123456",
        "JLC_SECRET_KEY": "sk-dummy-abcdef",
    }
    st = ps.handle_provider_status(env=full_env)
    assert st["ok"] is True
    assert st["configured_providers"] == ["lcsc"]
    assert st["providers"]["lcsc"]["mode"] == "jop_api"
    assert st["providers"]["lcsc"]["env_vars"] == ["JLC_APP_ID", "JLC_ACCESS_KEY", "JLC_SECRET_KEY"]
    assert st["providers"]["lcsc"]["missing_env_vars"] == []
    dumped = json.dumps(st, ensure_ascii=False)
    for secret_val in ("100000000000000001", "ak-dummy-123456", "sk-dummy-abcdef"):
        assert secret_val not in dumped

    partial_env = {"JLC_APP_ID": "100000000000000001", "JLC_ACCESS_KEY": "ak-only"}
    st_partial = ps.handle_provider_status(env=partial_env)
    assert st_partial["configured_providers"] == []
    assert st_partial["providers"]["lcsc"]["mode"] == "unconfigured"
    assert st_partial["providers"]["lcsc"]["env_vars"] == [
        "JLC_APP_ID",
        "JLC_ACCESS_KEY",
        "JLC_SECRET_KEY",
    ]
    assert st_partial["providers"]["lcsc"]["missing_env_vars"] == ["JLC_SECRET_KEY"]
    assert "JLC_SECRET_KEY" in st_partial["providers"]["lcsc"]["config_error"]
    assert "ak-only" not in json.dumps(st_partial)
    assert "100000000000000001" not in json.dumps(st_partial)

    # P1-1 regression: handle_part_search and handle_compare_bom preserve JOP diagnostic text
    part_partial = ps.handle_part_search({"query": "LM358", "providers": ["lcsc"]}, env=partial_env)
    assert part_partial["ok"] is False
    assert part_partial["code"] == "ALL_PROVIDERS_FAILED"
    assert "incomplete JLC JOP credentials; missing: JLC_SECRET_KEY" in part_partial["error"]
    assert "incomplete JLC JOP credentials; missing: JLC_SECRET_KEY" in part_partial["provider_status"]["lcsc"]["config_error"]

    bom_partial = ps.handle_compare_bom(
        {"items": [{"ref": "U1", "query": "LM358", "qty": 10}], "providers": ["lcsc"]},
        env=partial_env,
    )
    assert bom_partial["ok"] is False
    assert "incomplete JLC JOP credentials; missing: JLC_SECRET_KEY" in bom_partial["warnings"][0]

    for bad_id in ('bad"id', "bad,id", "bad id", "bad\\id", "bad=id", "bad\tid", "中文id"):
        st_hdr = ps.handle_provider_status(
            env={"JLC_APP_ID": bad_id, "JLC_ACCESS_KEY": "ak-dummy", "JLC_SECRET_KEY": "sk-dummy"}
        )
        assert st_hdr["configured_providers"] == []
        assert "forbidden header characters" in st_hdr["providers"]["lcsc"]["config_error"]

    # Coexistence: complete JLC_* takes priority over LCSC_API_KEY/SECRET
    st_coexist = ps.handle_provider_status(
        env={**full_env, "LCSC_API_KEY": "legacy-k", "LCSC_API_SECRET": "legacy-s"}
    )
    assert st_coexist["providers"]["lcsc"]["mode"] == "jop_api"

    for bad_base in ("http://open-api.jlc.com", "https://localhost:8443", "https://127.0.0.1"):
        called = False

        def _boom(*_a: Any, **_kw: Any) -> ps.HttpResponse:
            nonlocal called
            called = True
            raise AssertionError("transport must not be called for unsafe JLC_API_BASE")

        res = ps.handle_part_search(
            {"query": "LM358", "providers": ["lcsc"]},
            env={**full_env, "JLC_API_BASE": bad_base},
            transport=_boom,
        )
        assert called is False
        assert res["ok"] is False
        assert res["code"] == "ALL_PROVIDERS_FAILED"
        assert res["all_providers_failed"] is True
        assert res["provider_status"]["lcsc"]["status"] == "error"
        assert "config_error" in res["provider_status"]["lcsc"]


def test_lcsc_jop_search_signing_and_payload_parsing() -> None:
    import base64
    import hashlib
    import hmac
    import re as _re

    env = {
        "JLC_APP_ID": "100000000000000001",
        "JLC_ACCESS_KEY": "ak-test-0011223344",
        "JLC_SECRET_KEY": "sk-test-supersecret-998877",
        "LCSC_CURRENCY": "USD",  # P1-3: JOP must still label prices as CNY
    }
    seen: dict[str, Any] = {}

    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        seen.update({"method": method, "url": url, "headers": headers, "body": body, "timeout": timeout})
        return _make_json_response(
            {
                "code": 200,
                "message": None,
                "data": [
                    {
                        "productId": 8427,
                        "productCode": "C7950",
                        "productModel": "LM358DR2G",
                        "productName": "单电源双运算放大器",
                        "brandName": "onsemi(安森美)",
                        "standard": "SOIC-8",
                        "description": "双运算放大器 LM Series",
                        "gdStockNum": 1304170,
                        "jsStockNum": "500",
                        "priceList": [
                            {"startStep": 10, "originPrice": 0.3129, "discountedPrice": 0.28},
                            {"startStep": 100, "originPrice": 0.2429, "discountedPrice": 0},
                            {"startStep": None, "qty": 1000, "originPrice": 0.19},
                        ],
                    },
                    {
                        "productId": "²³",
                        "productCode": "C88888",
                        "productModel": "LM358UNICODE",
                        "gdStockNum": -10,
                        "jsStockNum": "1,200",
                        "priceList": [{"startStep": 1, "originPrice": 1.25}],
                    },
                    {
                        "productId": "８４２７",
                        "productCode": "C88889",
                        "productModel": "LM358FULLWIDTH",
                        "gdStockNum": True,
                        "jsStockNum": 20,
                        "priceList": [{"startStep": 1, "originPrice": 2.0}],
                    },
                    {
                        "productId": 99999,
                        "productCode": "C99999",
                        "productModel": "LM358OOS",
                        "brandName": "TEST",
                        "standard": "SOP-8",
                        "gdStockNum": 0,
                        "jsStockNum": 0,
                        "priceList": [{"startStep": 1, "originPrice": 1.25}],
                    },
                ],
            }
        )

    res = ps.handle_part_search(
        {"query": "电阻LM358", "providers": ["lcsc"], "limit": 2, "in_stock_only": True},
        env=env,
        transport=_transport,
    )
    assert res["ok"] is True
    assert res["result_count"] == 2
    assert seen["method"] == "POST"
    assert seen["url"] == "https://open-api.jlc.com/lcsc/openapi/product/search/global"
    assert seen["headers"]["Content-Type"] == "application/json"
    expected_body = '{"keyword":"电阻LM358"}'
    assert seen["body"] == expected_body.encode()

    auth = seen["headers"]["Authorization"]
    m = _re.fullmatch(
        r'JOP appid="([^"]+)",accesskey="([^"]+)",nonce="([0-9a-f]{32})",timestamp="(\d+)",signature="([^"]+)"',
        auth,
    )
    assert m is not None, f"unexpected Authorization header: {auth}"
    appid, accesskey, nonce, ts, sig = m.groups()
    assert appid == env["JLC_APP_ID"]
    assert accesskey == env["JLC_ACCESS_KEY"]
    expected_s2s = f"POST\n/lcsc/openapi/product/search/global\n{ts}\n{nonce}\n{expected_body}\n"
    expected_sig = base64.b64encode(
        hmac.new(env["JLC_SECRET_KEY"].encode("utf-8"), expected_s2s.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    assert sig == expected_sig

    hit = res["results"][0]
    assert hit["provider"] == "lcsc"
    assert hit["mpn"] == "LM358DR2G"
    assert hit["manufacturer"] == "onsemi(安森美)"
    assert hit["distributor_sku"] == "C7950"
    assert hit["package"] == "SOIC-8"
    assert hit["stock"] == 1304670
    assert hit["moq"] == 10
    assert hit["product_url"] == "https://item.szlcsc.com/8427.html"
    assert hit["price_breaks"] == [
        {"qty": 10, "unit_price": 0.28, "currency": "CNY"},
        {"qty": 100, "unit_price": 0.2429, "currency": "CNY"},
        {"qty": 1000, "unit_price": 0.19, "currency": "CNY"},
    ]
    # P1-2: Unicode superscript productId must not crash and falls back to SKU search URL
    hit2 = res["results"][1]
    assert hit2["distributor_sku"] == "C88888"
    assert hit2["stock"] == 1200
    assert hit2["product_url"] == "https://so.szlcsc.com/global.html?k=C88888"

    dumped = json.dumps(res, ensure_ascii=False)
    for leaked in (env["JLC_APP_ID"], env["JLC_ACCESS_KEY"], env["JLC_SECRET_KEY"], sig, "JOP appid="):
        assert leaked not in dumped

    # Fullwidth digits productId also falls back cleanly, and bool/0 ignored
    res_ids = ps.handle_part_search(
        {"query": "C54951947", "providers": ["lcsc"]},
        env=env,
        transport=lambda *_a, **_kw: _make_json_response(
            {
                "code": 200,
                "data": [
                    {
                        "productId": "８４２７",
                        "productCode": "C54951947",
                        "productModel": "LM358P8",
                        "productName": "LM358P8运放",
                        "gdStockNum": 100,
                        "priceList": [{"startStep": 5, "discountedPrice": 0.59877}],
                    },
                    {
                        "productId": True,
                        "productCode": "C54951948",
                        "productModel": "LM358B",
                        "gdStockNum": 10,
                        "priceList": [{"startStep": 1, "productPrice": 0, "price": 1.2}],
                    },
                ],
            }
        ),
    )
    assert res_ids["results"][0]["product_url"] == "https://so.szlcsc.com/global.html?k=C54951947"
    assert res_ids["results"][0]["description"] == "LM358P8运放"
    assert res_ids["results"][1]["product_url"] == "https://so.szlcsc.com/global.html?k=C54951948"
    assert res_ids["results"][1]["price_breaks"] == []

    # JOP API non-200 code fails loud
    res_api_err = ps.handle_part_search(
        {"query": "LM358", "providers": ["lcsc"]},
        env=env,
        transport=lambda *_a, **_kw: _make_json_response(
            {"code": 401, "success": False, "message": "Invalid JOP signature format", "traceId": "tr-123"}
        ),
    )
    assert res_api_err["ok"] is False
    assert "Invalid JOP signature format" in res_api_err["error"]


def test_lcsc_jop_error_redacts_secrets_and_jop_header() -> None:
    env = {
        "JLC_APP_ID": "100000000000000001",
        "JLC_ACCESS_KEY": "ak-leak-probe-9876",
        "JLC_SECRET_KEY": "sk-leak-probe-5432-longsecret",
    }
    captured_auth: list[str] = []

    def _err_transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        captured_auth.append(headers["Authorization"])
        return ps.HttpResponse(
            status=401,
            body=(
                f'bad auth: {headers["Authorization"]} '
                f'ak={env["JLC_ACCESS_KEY"]} sk={env["JLC_SECRET_KEY"]}'
            ).encode(),
        )

    res = ps.handle_part_search({"query": "LM358", "providers": ["lcsc"]}, env=env, transport=_err_transport)
    assert res["ok"] is False
    assert res["code"] == "ALL_PROVIDERS_FAILED"
    dumped = json.dumps(res, ensure_ascii=False)
    assert captured_auth
    sig = captured_auth[0].split('signature="', 1)[1].rstrip('"')
    for leaked in (env["JLC_APP_ID"], env["JLC_ACCESS_KEY"], env["JLC_SECRET_KEY"], sig, "appid=", "accesskey="):
        assert leaked not in dumped
    assert "JOP [REDACTED]" in dumped

    # Non-header JOP text keeps full diagnostics including traceId
    res_diag = ps.handle_part_search(
        {"query": "LM358", "providers": ["lcsc"]},
        env=env,
        transport=lambda *_a, **_kw: ps.HttpResponse(
            status=401,
            body=b'{"code":401,"msg":"Invalid JOP signature format","traceId":"abc123"}',
        ),
    )
    assert "Invalid JOP signature format" in res_diag["error"]
    assert "abc123" in res_diag["error"]

    # Boundary straddling 240-char snippet redacts BEFORE truncation
    res_boundary = ps.handle_part_search(
        {"query": "LM358", "providers": ["lcsc"]},
        env=env,
        transport=lambda *_a, **_kw: ps.HttpResponse(
            status=401,
            body=(("x" * 228) + env["JLC_SECRET_KEY"]).encode(),
        ),
    )
    assert "sk-leak-probe" not in res_boundary["error"]

    # JSON-escaped slash inside signature is redacted
    escaped = ps.redact_secrets(r'{"sig":"ab\/cd\/ef=="}', ("ab/cd/ef==",))
    assert "ab" not in escaped and "[REDACTED]" in escaped


def test_lcsc_jop_bom_multicurrency_and_cli_no_leak() -> None:
    env = {
        "MOUSER_API_KEY": "mk-dummy-bom",
        "JLC_APP_ID": "100000000000000001",
        "JLC_ACCESS_KEY": "ak-cli-secret-111",
        "JLC_SECRET_KEY": "sk-cli-secret-222",
    }

    def _transport(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> ps.HttpResponse:
        if "open-api.jlc.com" in url:
            return _make_json_response(
                {
                    "code": 200,
                    "data": [
                        {
                            "productId": 8427,
                            "productCode": "C7950",
                            "productModel": "LM358DR",
                            "brandName": "TI",
                            "standard": "SOIC-8",
                            "gdStockNum": 5000,
                            "priceList": [{"startStep": 1, "discountedPrice": 0.7}],
                        }
                    ],
                }
            )
        return _make_json_response(
            {
                "SearchResults": {
                    "Parts": [
                        {
                            "ManufacturerPartNumber": "LM358DR",
                            "Manufacturer": "TI",
                            "MouserPartNumber": "595-LM358DR",
                            "AvailabilityInStock": "2000",
                            "LifecycleStatus": "Active",
                            "PriceBreaks": [{"Quantity": 1, "Price": "$0.20", "Currency": "USD"}],
                        }
                    ]
                }
            }
        )

    bom = ps.handle_compare_bom(
        {"items": [{"ref": "U1", "query": "LM358DR", "qty": 100}], "providers": ["mouser", "lcsc"]},
        env=env,
        transport=_transport,
    )
    assert bom["ok"] is True
    assert bom["items"][0]["multi_currency_candidates"] is True
    assert set(bom["items"][0]["best_by_currency"].keys()) == {"CNY", "USD"}
    assert bom["items"][0]["best_by_currency"]["CNY"]["provider"] == "lcsc"
    assert bom["items"][0]["best_by_currency"]["CNY"]["extended_price"] == 70.0
    assert bom["items"][0]["best_by_currency"]["USD"]["provider"] == "mouser"
    assert bom["items"][0]["best_by_currency"]["USD"]["extended_price"] == 20.0
    assert set(bom["summary"]["totals_by_currency"].keys()) == {"CNY"}
    assert bom["summary"]["totals_by_currency"]["CNY"] == {"extended_price": 70.0, "item_count": 1}

    proc = _run_module_cli(
        ["--invoke"],
        stdin_payload={
            "tool": "mcp__part_search__part_provider_status",
            "action": "part_provider_status",
            "service": "part_search",
            "arguments": {},
            "caller": {"principal": "user-1"},
        },
        env_overrides={
            "JLC_APP_ID": "100000000000000001",
            "JLC_ACCESS_KEY": "ak-cli-secret-111",
            "JLC_SECRET_KEY": "sk-cli-secret-222",
        },
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["configured_providers"] == ["lcsc"]
    assert out["providers"]["lcsc"]["mode"] == "jop_api"
    for leaked in ("100000000000000001", "ak-cli-secret-111", "sk-cli-secret-222"):
        assert leaked not in proc.stdout
        assert leaked not in proc.stderr

