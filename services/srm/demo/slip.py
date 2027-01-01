"""Printable A4 delivery slip HTML & PDF generator (pure stdlib + optional local Chrome)."""

from __future__ import annotations

import html
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..qr import render_qr_minimal_pdf, render_qr_svg
from ..types import DocRecord, DocStatus, PartnerRecord, format_decimal

_INVALID_STATES = frozenset({DocStatus.VOIDED, DocStatus.EXPIRED, DocStatus.REJECTED})
_RECEIVED_STATES = frozenset({DocStatus.ARRIVED_PENDING_IQC, DocStatus.IN_IQC, DocStatus.STOCKED})

_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)

_STATUS_LABELS: dict[DocStatus, str] = {
    DocStatus.PENDING_APPROVAL: "待采购确认（暂不可送货）",
    DocStatus.APPROVED_READY: "已放行待到货",
    DocStatus.ARRIVED_PENDING_IQC: "已收货待检",
    DocStatus.IN_IQC: "IQC 检验中",
    DocStatus.STOCKED: "已入库",
    DocStatus.REJECTED: "已驳回（作废）",
    DocStatus.VOIDED: "已作废（严禁扫码）",
    DocStatus.EXPIRED: "已过期（额度已释放）",
}


def find_headless_chrome() -> str | None:
    """Locate a local Chrome/Edge binary for high-fidelity CJK PDF printing."""
    override = os.environ.get("SRM_CHROME_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    for candidate in _CHROME_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def render_delivery_slip_html(doc: DocRecord, partner: PartnerRecord) -> str:
    """Render an A4 printable delivery slip HTML with real SVG QR code and XSS escaping."""
    esc = html.escape
    is_invalid = doc.status in _INVALID_STATES
    is_received = doc.status in _RECEIVED_STATES
    has_live_qr = bool(doc.qr_token) and doc.status == DocStatus.APPROVED_READY
    status_label = _STATUS_LABELS.get(doc.status, doc.status.value)

    if has_live_qr and doc.qr_token:
        qr_block = (
            '<div class="qr-wrap">'
            f'{render_qr_svg(doc.qr_token, module_px=4, quiet_modules=4, label=f"送货单 {doc.doc_no} 二维码")}'
            f'<div class="qr-token">{esc(doc.qr_token)}</div>'
            '<div class="qr-hint">仓库 PDA 扫码收货时将实时复核 ERP 余量</div>'
            "</div>"
        )
    elif is_received:
        qr_block = (
            '<div class="qr-wrap qr-empty">'
            f'<div class="qr-placeholder">{esc("已收货 / 仅供留档（请勿重复扫码）")}</div>'
            "</div>"
        )
    else:
        badge = "作废 / 不可扫码" if is_invalid else "待放行（暂未签发二维码）"
        qr_block = (
            '<div class="qr-wrap qr-empty">'
            f'<div class="qr-placeholder">{esc(badge)}</div>'
            "</div>"
        )

    watermark = (
        f'<div class="watermark">{esc(status_label)}</div>' if is_invalid else ""
    )

    row_parts: list[str] = []
    for ln in doc.lines:
        actual = "—" if ln.actual_qty is None else format_decimal(ln.actual_qty)
        row_parts.append(
            "<tr>"
            f'<td class="mono">{ln.line_no}</td>'
            f'<td class="mono">{esc(ln.ref_doc_no)} #{ln.ref_line_no}</td>'
            f'<td class="mono">{esc(ln.item_no)}</td>'
            f"<td>{esc(ln.item_name)} {esc(ln.spec)}</td>"
            f'<td class="mono">{esc(ln.batch_no or "—")}</td>'
            f'<td class="mono num">{esc(format_decimal(ln.req_qty))} {esc(ln.unit)}</td>'
            f'<td class="mono num">{esc(actual)}</td>'
            f'<td class="mono">{esc(ln.warehouse or "—")}</td>'
            "</tr>"
        )
    rows_html = "".join(row_parts)
    eta = str(doc.extra.get("eta_date", "—"))
    expires = doc.expires_at or "—"
    buyer = doc.routed_buyer or "—"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:;">
<title>送货单 {esc(doc.doc_no)} v{doc.version}</title>
<style>
  @page {{ size: A4 portrait; margin: 12mm; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", -apple-system, sans-serif;
    color: #1c1a17;
    background: #fff;
    font-size: 12px;
    line-height: 1.5;
  }}
  .sheet {{ position: relative; max-width: 186mm; margin: 0 auto; padding: 8px 4px; }}
  .watermark {{
    position: fixed;
    top: 40%;
    left: 10%;
    right: 10%;
    text-align: center;
    font-size: 46px;
    font-weight: 800;
    color: rgba(176, 38, 30, 0.22);
    border: 4px solid rgba(176, 38, 30, 0.28);
    padding: 12px;
    transform: rotate(-18deg);
    pointer-events: none;
  }}
  header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    border-bottom: 2px solid #1c1a17;
    padding-bottom: 12px;
    margin-bottom: 14px;
    gap: 16px;
  }}
  h1 {{ margin: 0 0 4px 0; font-size: 20px; letter-spacing: 0.01em; }}
  .meta {{ font-size: 11px; color: #4f4a43; }}
  .meta strong {{ color: #1c1a17; }}
  .qr-wrap {{
    text-align: center;
    border: 1px solid #d4cec4;
    padding: 8px;
    border-radius: 4px;
    min-width: 168px;
    background: #fff;
  }}
  .qr-wrap svg {{ display: block; margin: 0 auto; width: 132px; height: 132px; }}
  .qr-token {{
    margin-top: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 9px;
    word-break: break-all;
    max-width: 152px;
  }}
  .qr-hint {{ font-size: 9px; color: #635c53; margin-top: 2px; }}
  .qr-empty {{ display: flex; align-items: center; justify-content: center; min-height: 148px; }}
  .qr-placeholder {{
    font-weight: 700;
    color: #9e2a22;
    font-size: 12px;
    border: 1px dashed #9e2a22;
    padding: 8px 10px;
  }}
  .grid {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px 16px;
    margin-bottom: 14px;
    padding: 10px 12px;
    background: #f7f4ee;
    border: 1px solid #ded8cc;
  }}
  .kv-label {{ font-size: 10px; color: #6b6359; }}
  .kv-val {{ font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; margin-bottom: 18px; }}
  th, td {{ border: 1px solid #c9c2b6; padding: 6px 8px; text-align: left; vertical-align: top; }}
  th {{ background: #efeae0; font-weight: 600; font-size: 11px; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }}
  .num {{ text-align: right; white-space: nowrap; }}
  .signs {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 24px;
    margin-top: 26px;
    padding-top: 12px;
    border-top: 1px solid #c9c2b6;
  }}
  .sign-line {{ border-bottom: 1px solid #1c1a17; height: 28px; margin-top: 6px; }}
  .foot {{
    margin-top: 18px;
    font-size: 10px;
    color: #6b6359;
    display: flex;
    justify-content: space-between;
  }}
</style>
</head>
<body>
<div class="sheet">
  {watermark}
  <header>
    <div>
      <h1>供应商送货协同单</h1>
      <div class="meta">单号：<strong class="mono">{esc(doc.doc_no)}</strong>　版本：<strong>v{doc.version}</strong>　状态：<strong>{esc(status_label)}</strong></div>
      <div class="meta">账套：<strong>{esc(doc.db)}</strong>　风险门禁：<strong>{esc(doc.gate_level.value.upper())}</strong>　核准路由：<strong>{esc(buyer)}</strong></div>
      <div class="meta">注：本单据为本地沙箱隔离演示单，不含价格与金额信息。</div>
    </div>
    {qr_block}
  </header>
  <section class="grid">
    <div><div class="kv-label">供应商</div><div class="kv-val">{esc(partner.name)} ({esc(partner.erp_code)})</div></div>
    <div><div class="kv-label">预计到货日</div><div class="kv-val mono">{esc(eta)}</div></div>
    <div><div class="kv-label">放行有效期至</div><div class="kv-val mono">{esc(expires)}</div></div>
    <div><div class="kv-label">来源渠道</div><div class="kv-val">{esc(doc.source_channel)}</div></div>
    <div><div class="kv-label">收货默认仓库</div><div class="kv-val mono">{esc(doc.lines[0].warehouse if doc.lines and doc.lines[0].warehouse else "01")}</div></div>
    <div><div class="kv-label">ERP 收货草稿</div><div class="kv-val mono">{esc(str(doc.erp_ref.get("receipt_no", "—")))}</div></div>
  </section>
  <table>
    <thead>
      <tr>
        <th>行</th>
        <th>采购订单号</th>
        <th>料号</th>
        <th>名称 / 规格</th>
        <th>批号</th>
        <th class="num">申报数量</th>
        <th class="num">实收数量</th>
        <th>仓库</th>
      </tr>
    </thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>
  <section class="signs">
    <div><div class="kv-label">供应商经办签章</div><div class="sign-line"></div></div>
    <div><div class="kv-label">仓库扫码签收</div><div class="sign-line"></div></div>
    <div><div class="kv-label">IQC 检验复核</div><div class="sign-line"></div></div>
  </section>
  <div class="foot">
    <span>生成时间：{esc(doc.updated_at)}</span>
    <span>SRM 协同核（本地沙箱隔离版）</span>
  </div>
</div>
</body>
</html>
"""


def render_delivery_slip_pdf(doc: DocRecord, partner: PartnerRecord) -> tuple[bytes, str]:
    """Generate PDF bytes and return (pdf_bytes, engine_name)."""
    chrome = find_headless_chrome()
    if chrome is not None:
        html_doc = render_delivery_slip_html(doc, partner)
        with tempfile.TemporaryDirectory(prefix="srm-slip-") as tmp:
            html_path = Path(tmp) / "slip.html"
            pdf_path = Path(tmp) / "slip.pdf"
            profile_dir = Path(tmp) / "chrome-profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            html_path.write_text(html_doc, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [
                        chrome,
                        "--headless",
                        "--disable-gpu",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--no-first-run",
                        "--no-default-browser-check",
                        f"--user-data-dir={profile_dir}",
                        "--no-pdf-header-footer",
                        f"--print-to-pdf={pdf_path}",
                        html_path.as_uri(),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError):
                proc = None
            if proc is not None and proc.returncode == 0 and pdf_path.is_file() and pdf_path.stat().st_size > 1000:
                return pdf_path.read_bytes(), "chrome"

    payload = doc.qr_token or f"INVALID:{doc.doc_no}:{doc.status.value}"
    lines = [
        f"Doc No: {doc.doc_no}  Version: v{doc.version}  Status: {doc.status.value}",
        f"DB: {doc.db}  Supplier ERP: {partner.erp_code}  Gate: {doc.gate_level.value}",
        f"Expires At: {doc.expires_at or '-'}  Buyer Route: {doc.routed_buyer or '-'}",
    ]
    for ln in doc.lines[:8]:
        lines.append(
            f"Line {ln.line_no}: {ln.ref_doc_no}#{ln.ref_line_no} {ln.item_no} qty={format_decimal(ln.req_qty)}"
        )
    if len(doc.lines) > 8:
        lines.append(f"... (+{len(doc.lines) - 8} more lines omitted)")
    return render_qr_minimal_pdf(payload, title=f"SRM Delivery Slip {doc.doc_no}", lines=lines), "stdlib_fallback"


__all__ = [
    "find_headless_chrome",
    "render_delivery_slip_html",
    "render_delivery_slip_pdf",
]
