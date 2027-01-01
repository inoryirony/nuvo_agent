"""QR encoding proof (including real Apple Vision scan) and isolated Demo E2E tests."""

from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from email.message import EmailMessage
from pathlib import Path

import pytest

from services.srm.demo.sandbox_data import SCENARIO_PRESETS
from services.srm.demo.server import create_server
from services.srm.qr import encode_qr_matrix, render_qr_minimal_pdf, render_qr_svg

CHROME_MAC = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

SWIFT_VISION_DECODE = r"""
import Foundation
import Vision
import AppKit

let path = CommandLine.arguments[1]
guard let img = NSImage(contentsOfFile: path),
      let cgImg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    fputs("LOAD_FAILED\n", stderr)
    exit(2)
}
let req = VNDetectBarcodesRequest()
req.symbologies = [.qr]
let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
try handler.perform([req])
guard let results = req.results as? [VNBarcodeObservation],
      let first = results.first,
      let payload = first.payloadStringValue else {
    fputs("NO_QR_FOUND\n", stderr)
    exit(3)
}
print(payload, terminator: "")
"""


def _http_json(base_url: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _http_bytes(base_url: str, path: str) -> tuple[int, bytes, dict[str, str]]:
    with urllib.request.urlopen(f"{base_url}{path}", timeout=30) as resp:
        return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}


def test_qr_matrix_svg_and_minimal_pdf() -> None:
    short_tok = "srm-123456"
    long_tok = "srm-" + "A1B2C3D4E5" * 11  # > 110 bytes (higher QR version)
    m_short = encode_qr_matrix(short_tok)
    m_long = encode_qr_matrix(long_tok)
    assert len(m_short) == len(m_short[0]) == 21  # Version 1
    assert len(m_long) == len(m_long[0]) >= 41
    assert len(m_long) > len(m_short)

    svg = render_qr_svg(short_tok, module_px=4, quiet_modules=4)
    assert svg.startswith("<svg ") and "</svg>" in svg and "rect" in svg

    pdf = render_qr_minimal_pdf(
        short_tok,
        title="SRM Delivery Slip",
        lines=["Doc: SN20270105-001", "Item: C0402-10UF x 400"],
    )
    assert pdf.startswith(b"%PDF-1.4")
    assert b"%%EOF" in pdf
    assert len(pdf) > 600


@pytest.mark.skipif(
    sys.platform != "darwin" or not CHROME_MAC.exists() or shutil.which("swift") is None,
    reason="requires macOS Chrome + Swift Vision framework",
)
@pytest.mark.parametrize(
    "payload",
    [
        "srm-short-01",
        "srm-9f8e7d6c5b4a3210-SN20270105-001-v1",
        "srm-" + "0123456789ABCDEF" * 6,
    ],
)
def test_qr_real_apple_vision_decode_roundtrip(tmp_path: Path, payload: str) -> None:
    svg = render_qr_svg(payload, module_px=6, quiet_modules=4)
    html_path = tmp_path / "qr.html"
    png_path = tmp_path / "qr.png"
    html_path.write_text(
        f"<!doctype html><html><body style='margin:24px;background:#fff'>{svg}</body></html>",
        encoding="utf-8",
    )
    r_chrome = subprocess.run(
        [
            str(CHROME_MAC),
            "--headless",
            "--disable-gpu",
            "--window-size=600,600",
            f"--screenshot={png_path}",
            html_path.as_uri(),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert r_chrome.returncode == 0 and png_path.exists(), r_chrome.stderr

    r_vision = subprocess.run(
        ["swift", "-e", SWIFT_VISION_DECODE, str(png_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r_vision.returncode == 0, r_vision.stderr
    assert r_vision.stdout == payload


@pytest.fixture
def demo_base_url(tmp_path: Path):
    server, _session = create_server(host="127.0.0.1", port=0, db_path=tmp_path / "isolated_demo.sqlite3")
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_demo_server_presets_and_isolation(demo_base_url: str) -> None:
    base_url = demo_base_url
    st_idx, html_bytes, hdrs = _http_bytes(base_url, "/")
    assert st_idx == 200 and "罗孚供应商送货协同".encode() in html_bytes
    assert hdrs.get("x-content-type-options") == "nosniff"
    st_s, state = _http_json(base_url, "GET", "/api/state")
    assert st_s == 200 and state["isolation"]["aide_coupled"] is False
    assert state["isolation"]["erp_coupled"] is False and len(state["presets"]) == 9
    assert state["policy"]["auto_approve_green"] is False
    assert state["policy"]["require_po_ack_for_green"] is True
    assert state["policy"]["direct_approve_partner_ids"] == []

    req = urllib.request.Request(f"{base_url}/static/../../server.py")
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(req, timeout=10)
    assert exc_info.value.code == 404

    by_id = {p["id"]: p for p in SCENARIO_PRESETS}
    # Step 1: Default policy requires PO ack + buyer approval (no green QR before buyer confirms).
    st1_raw, r1_raw = _http_json(base_url, "POST", "/api/submit", by_id["p1_excel_clean"]["payload"])
    assert st1_raw == 200 and r1_raw["doc"]["gate_level"] == "yellow"
    assert "auto_approve_disabled" in r1_raw["doc"]["ai_review"]["gate_reasons"]
    assert "po_not_acked:PO202701001#1" in r1_raw["doc"]["ai_review"]["gate_reasons"]

    # Buyer rejects un-acked draft, pushes PO202701001 via WeChat, supplier confirms clean ack.
    assert _http_json(base_url, "POST", "/api/decide", {"doc_no": r1_raw["doc"]["doc_no"], "decision": "reject", "reason": "先回签"})[0] == 200
    st_pp, r_pp = _http_json(base_url, "POST", "/api/po-push", {"db": "newnuvo", "po_no": "PO202701001"})
    assert st_pp == 200 and r_pp["doc"]["extra"]["ack_state"] == "awaiting_supplier"
    st_pa, r_pa = _http_json(base_url, "POST", "/api/po-ack", {"doc_no": r_pp["doc"]["doc_no"]})
    assert st_pa == 200 and r_pa["doc"]["extra"]["ack_state"] == "confirmed"

    # Toggle Huali direct-approve whitelist -> now confirmed PO goes GREEN with QR PDF immediately!
    st_wl, r_wl = _http_json(base_url, "POST", "/api/toggle-direct-whitelist", {"partner_id": "sup_huali", "enabled": True})
    assert st_wl == 200 and "sup_huali" in r_wl["direct_approve_partner_ids"]

    st1, r1 = _http_json(base_url, "POST", "/api/submit", by_id["p1_excel_clean"]["payload"])
    assert st1 == 200 and r1["doc"]["gate_level"] == "green" and r1["doc"]["status"] == "approved_ready"

    st_h, slip_html, slip_hdrs = _http_bytes(base_url, f"/api/docs/{r1['doc']['doc_no']}/slip")
    assert st_h == 200 and b"<svg" in slip_html and "default-src 'none'" in slip_hdrs["content-security-policy"]
    st_p, pdf_bytes, pdf_hdrs = _http_bytes(base_url, f"/api/docs/{r1['doc']['doc_no']}/pdf")
    assert st_p == 200 and pdf_bytes.startswith(b"%PDF-") and pdf_hdrs["x-srm-pdf-engine"] in {"chrome", "stdlib_fallback"}

    _, r2 = _http_json(base_url, "POST", "/api/submit", by_id["p2_excel_sneaky_body"]["payload"])
    _, r3 = _http_json(base_url, "POST", "/api/submit", by_id["p3_qq_spf_neutral"]["payload"])
    assert r2["doc"]["gate_level"] == "yellow" and "buyer_wxl" in r2["doc"]["routed_buyer"]
    assert r3["doc"]["gate_level"] == "yellow" and "manager_ke" in r3["doc"]["routed_buyer"]

    st4, r4 = _http_json(base_url, "POST", "/api/submit", by_id["p4_spf_fail"]["payload"])
    st5, r5 = _http_json(base_url, "POST", "/api/submit", by_id["p5_cross_supplier_price"]["payload"])
    assert st4 == 400 and "email_auth_failed" in r4["reasons"] and st5 == 400 and r5["error_type"] == "GateRejectedError"

    # Push & ack PO202701002 so merged PO1+PO2 with Huali whitelist goes green.
    _, r_pp2 = _http_json(base_url, "POST", "/api/po-push", {"db": "newnuvo", "po_no": "PO202701002"})
    assert _http_json(base_url, "POST", "/api/po-ack", {"doc_no": r_pp2["doc"]["doc_no"]})[0] == 200
    st7, r7 = _http_json(base_url, "POST", "/api/submit", by_id["p7_multi_po_merge"]["payload"])
    assert st7 == 200 and r7["doc"]["gate_level"] == "green" and len(r7["doc"]["lines"]) == 2

    assert _http_json(base_url, "POST", "/api/submit", by_id["p6_prompt_injection"]["payload"])[0] == 400
    assert _http_json(base_url, "POST", "/api/reset", {})[0] == 200
    st6_clean, r6_clean = _http_json(base_url, "POST", "/api/submit", by_id["p6_prompt_injection"]["payload"])
    st8, r8 = _http_json(base_url, "POST", "/api/submit", by_id["p8_qms_reject_warning"]["payload"])
    assert st6_clean == 200 and r6_clean["doc"]["gate_level"] == "yellow"
    assert st8 == 200 and r8["doc"]["gate_level"] == "yellow" and "buyer_lj" in r8["doc"]["routed_buyer"]


def test_demo_server_lifecycle_recheck_expiry_and_reset(demo_base_url: str) -> None:
    base_url = demo_base_url
    by_id = {p["id"]: p for p in SCENARIO_PRESETS}
    # Complete Step 1 (push -> split-batch ack -> buyer approve) before Step 2..4.
    _, r_pp = _http_json(base_url, "POST", "/api/po-push", {"db": "newnuvo", "po_no": "PO202701001"})
    st_sp, r_sp = _http_json(
        base_url,
        "POST",
        "/api/po-ack",
        {
            "doc_no": r_pp["doc"]["doc_no"],
            "promised_batches": [
                {"po_line_no": 1, "promised_date": "2027-01-08", "promised_qty": "700"},
                {"po_line_no": 1, "promised_date": "2027-01-12", "promised_qty": "300"},
                {"po_line_no": 2, "promised_date": "2027-01-08", "promised_qty": "1800"},
            ],
            "note": "分两批交货",
        },
    )
    assert st_sp == 200 and r_sp["doc"]["extra"]["ack_state"] == "awaiting_buyer"
    st_ap, r_ap = _http_json(base_url, "POST", "/api/decide", {"doc_no": r_pp["doc"]["doc_no"], "decision": "approve", "reason": "同意分两批"})
    assert st_ap == 200 and r_ap["doc"]["extra"]["ack_state"] == "confirmed"

    # Submit under default buyer-confirm policy, then buyer approves to mint QR.
    _, r1_pending = _http_json(base_url, "POST", "/api/submit", by_id["p1_excel_clean"]["payload"])
    assert r1_pending["doc"]["status"] == "pending_approval"
    st_g, r1 = _http_json(base_url, "POST", "/api/decide", {"doc_no": r1_pending["doc"]["doc_no"], "decision": "approve", "reason": "采购确认发货"})
    assert st_g == 200 and r1["doc"]["status"] == "approved_ready" and r1["doc"]["qr_token"]
    doc_green = r1["doc"]

    _, r2 = _http_json(base_url, "POST", "/api/submit", by_id["p2_excel_sneaky_body"]["payload"])

    st_m, rm = _http_json(
        base_url,
        "POST",
        "/api/decide",
        {
            "doc_no": r2["doc"]["doc_no"],
            "decision": "modify_approve",
            "reason": "改到 100",
            "revised_lines": [{"po_no": "PO202701001", "po_line_no": 1, "item_no": "C0402-10UF", "req_qty": "100"}],
        },
    )
    assert st_m == 200 and rm["doc"]["version"] == 2 and rm["doc"]["status"] == "approved_ready"

    _http_json(base_url, "POST", "/api/erp-mutate", {"db": "newnuvo", "po_no": "PO202701001", "po_line_no": 1, "status": "closed"})
    st_blk, r_blk = _http_json(
        base_url, "POST", "/api/scan", {"qr_token": doc_green["qr_token"], "lines": [{"line_no": 1, "actual_qty": "400"}]}
    )
    assert st_blk == 400 and any(r.startswith("scan_erp_po_not_open") for r in r_blk["reasons"])

    _http_json(base_url, "POST", "/api/erp-mutate", {"db": "newnuvo", "po_no": "PO202701001", "po_line_no": 1, "status": "open"})
    _http_json(base_url, "POST", "/api/toggle-notifier-fault", {"enabled": True})
    st_ok, r_ok = _http_json(
        base_url,
        "POST",
        "/api/scan",
        {"qr_token": doc_green["qr_token"], "lines": [{"line_no": 1, "actual_qty": "400", "location": "A-01-02"}]},
    )
    assert st_ok == 200 and r_ok["doc"]["status"] == "arrived_pending_iqc"
    assert r_ok["doc"]["lines"][0]["warehouse"] == "01" and r_ok["doc"]["lines"][0]["location"] == "A-01-02"

    assert _http_json(base_url, "POST", "/api/advance-iqc", {"doc_no": doc_green["doc_no"]})[0] == 200
    st_stk, r_stk = _http_json(base_url, "POST", "/api/mark-stocked", {"doc_no": doc_green["doc_no"]})
    assert st_stk == 200 and r_stk["doc"]["status"] == "stocked"

    # Toggle whitelist so p9_expiry_demo (PO202701001#1, 150 <= 700-500) gets green; expiry must skip PO_PUSH.
    assert _http_json(base_url, "POST", "/api/toggle-direct-whitelist", {"partner_id": "sup_huali", "enabled": True})[0] == 200
    _, r9 = _http_json(base_url, "POST", "/api/submit", by_id["p9_expiry_demo"]["payload"])
    assert r9["doc"]["status"] == "approved_ready"
    _http_json(base_url, "POST", "/api/clock-advance", {"days": 8})
    st_ex, r_ex = _http_json(base_url, "POST", "/api/expire-stale", {})
    assert st_ex == 200 and r9["doc"]["doc_no"] in r_ex["expired_doc_nos"]
    assert r_pp["doc"]["doc_no"] not in r_ex["expired_doc_nos"]

    st_eh, exp_html, _ = _http_bytes(base_url, f"/api/docs/{r9['doc']['doc_no']}/slip")
    assert st_eh == 200 and "已过期（额度已释放）".encode() in exp_html
    assert "仓库 PDA 扫码收货时将实时复核".encode() not in exp_html

    st_rst, r_rst = _http_json(base_url, "POST", "/api/reset", {})
    assert st_rst == 200 and r_rst["state"]["docs"] == []

    # Invalid inputs return 400 (never 500) and unknown POST returns 404.
    st_bad_date, _ = _http_json(base_url, "POST", "/api/submit", {**by_id["p1_excel_clean"]["payload"], "eta_date": "bad-date"})
    assert st_bad_date == 400
    st_bad_days, _ = _http_json(base_url, "POST", "/api/clock-advance", {"days": "not-an-int"})
    assert st_bad_days == 400
    st_404, _ = _http_json(base_url, "POST", "/api/nonexistent", {})
    assert st_404 == 404


def _build_eml_bytes(subject: str, auth_header: str, body: str, csv_bytes: bytes) -> bytes:
    msg = EmailMessage()
    msg["From"] = "ship@hongyuan.example"
    msg["To"] = "srm@nuvo.example"
    msg["Subject"] = subject
    msg["Authentication-Results"] = auth_header
    msg.set_content(body)
    msg.add_attachment(csv_bytes, maintype="text", subtype="csv", filename="delivery.csv")
    return msg.as_bytes()


def test_demo_templates_and_po_import_persistence(tmp_path: Path) -> None:
    from services.srm.demo.server import DemoSession

    db_file = tmp_path / "imp_po.sqlite3"
    server, _session = create_server(host="127.0.0.1", port=0, db_path=db_file)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        for name in ("po.xlsx", "delivery.xlsx"):
            st, data, _ = _http_bytes(base_url, f"/api/templates/{name}")
            assert st == 200 and data.startswith(b"PK\x03\x04")
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                assert "xl/worksheets/sheet1.xml" in zf.namelist()
        for name in ("po.csv", "delivery.csv"):
            st, data, _ = _http_bytes(base_url, f"/api/templates/{name}")
            assert st == 200 and data.startswith(b"\xef\xbb\xbf")

        _, po_xlsx, _ = _http_bytes(base_url, "/api/templates/po.xlsx")
        st_po, r_po = _http_json(base_url, "POST", "/api/import/po", {"filename": "po.xlsx", "content_b64": base64.b64encode(po_xlsx).decode("ascii")})
        assert st_po == 200 and r_po["imported_pos"] == 1 and r_po["imported_partners"] == 1

        tsv = "采购单号\t供应商名称\t物料编码\t订单数量\t单价\nPO202701999\t鑫创精密（测试）\tIC-TEST-01\t200\t1.25\n"
        st_tsv, r_tsv = _http_json(base_url, "POST", "/api/import/po", {"raw_text": tsv})
        assert st_tsv == 200 and r_tsv["imported_pos"] == 1 and r_tsv["imported_partners"] == 1

        st_bad, _ = _http_json(base_url, "POST", "/api/import/po", {"filename": "bad.xlsx", "content_b64": base64.b64encode(b"not-a-zip").decode("ascii")})
        assert st_bad == 400
    finally:
        server.shutdown()
        server.server_close()

    restarted = DemoSession(db_path=db_file)
    snap = restarted.snapshot()
    assert any(p["po_no"] == "PO202701888" for p in snap["erp_po_ledger"])
    assert any(p["po_no"] == "PO202701999" for p in snap["erp_po_ledger"])
    after_reset = restarted.reset()
    assert not any(p["po_no"] == "PO202701888" for p in after_reset["erp_po_ledger"])
    assert not restarted.imported_pos_path.exists()


def test_demo_delivery_import_xlsx_and_eml_rules(demo_base_url: str) -> None:
    base_url = demo_base_url
    _, po_xlsx, _ = _http_bytes(base_url, "/api/templates/po.xlsx")
    assert _http_json(base_url, "POST", "/api/import/po", {"filename": "po.xlsx", "content_b64": base64.b64encode(po_xlsx).decode("ascii")})[0] == 200

    # Push & ack the imported PO, then submit delivery xlsx -> default buyer confirm -> approve -> PDF.
    st_pp, r_pp = _http_json(base_url, "POST", "/api/po-push", {"db": "newnuvo", "po_no": "PO202701888"})
    assert st_pp == 200 and _http_json(base_url, "POST", "/api/po-ack", {"doc_no": r_pp["doc"]["doc_no"]})[0] == 200

    _, del_xlsx, _ = _http_bytes(base_url, "/api/templates/delivery.xlsx")
    st_d, r_d = _http_json(base_url, "POST", "/api/import/delivery", {"filename": "delivery.xlsx", "content_b64": base64.b64encode(del_xlsx).decode("ascii"), "mode": "submit"})
    assert st_d == 200 and r_d["doc"]["status"] == "pending_approval"
    assert r_d["doc"]["ai_review"]["gate_reasons"] == ["auto_approve_disabled"]
    st_da, r_da = _http_json(base_url, "POST", "/api/decide", {"doc_no": r_d["doc"]["doc_no"], "decision": "approve", "reason": "采购同意发货"})
    assert st_da == 200 and r_da["doc"]["status"] == "approved_ready"
    st_pdf, pdf_bytes, _ = _http_bytes(base_url, f"/api/docs/{r_da['doc']['doc_no']}/pdf")
    assert st_pdf == 200 and pdf_bytes.startswith(b"%PDF-")

    _, del_csv, _ = _http_bytes(base_url, "/api/templates/delivery.csv")
    eml_yellow = _build_eml_bytes("Re: PO202701888 送货回执", "mx.nuvo.example; spf=pass", "这批临时换替代料，涨价5%，请知悉\n--\n宏远发货", del_csv.replace(b"500", b"200"))
    st_ey, r_ey = _http_json(base_url, "POST", "/api/import/delivery", {"filename": "reply.eml", "content_b64": base64.b64encode(eml_yellow).decode("ascii"), "mode": "submit"})
    assert st_ey == 200 and r_ey["doc"]["gate_level"] == "yellow"
    assert "email_body_requires_ai_review" in r_ey["doc"]["ai_review"]["gate_reasons"]

    eml_red = _build_eml_bytes("PO202701888", "mx.nuvo.example; spf=fail", "送货", del_csv.replace(b"500", b"100"))
    st_er, r_er = _http_json(base_url, "POST", "/api/import/delivery", {"filename": "spoof.eml", "content_b64": base64.b64encode(eml_red).decode("ascii"), "mode": "submit"})
    assert st_er == 400 and "email_auth_failed" in r_er["reasons"]
