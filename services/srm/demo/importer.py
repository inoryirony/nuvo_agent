"""Pure-stdlib spreadsheet (.xlsx/.csv/.tsv) and email (.eml/text) importer for the isolated SRM demo."""

from __future__ import annotations

import csv
import email
import email.policy
import hashlib
import io
import re
import zipfile
from datetime import date, timedelta
from email.message import Message
from email.utils import parseaddr
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from ..types import PartnerRecord, PoLineSnapshot, ValidationError, format_decimal, parse_decimal

MAX_UPLOAD_BYTES = 2_097_152
MAX_ZIP_ENTRY_BYTES = 4_194_304
MAX_ZIP_TOTAL_BYTES = 12_582_912
MAX_IMPORT_ROWS = 500

PO_TEMPLATE_HEADERS: tuple[str, ...] = (
    "采购订单号",
    "行号",
    "供应商编码",
    "供应商名称",
    "供应商邮箱",
    "物料编码",
    "物料名称",
    "规格型号",
    "单位",
    "订单数量",
    "已收数量",
    "单价",
    "交期",
    "采购员",
    "状态",
)

PO_TEMPLATE_ROWS: tuple[tuple[str, ...], ...] = (
    (
        "PO202701888",
        "1",
        "V-0888",
        "宏远电子科技（示例）",
        "ship@hongyuan.example",
        "C0603-1UF",
        "贴片电容",
        "0603 1uF 25V X7R",
        "PCS",
        "1000",
        "0",
        "0.045",
        "2027-01-12",
        "王小丽",
        "open",
    ),
)

DELIVERY_TEMPLATE_HEADERS: tuple[str, ...] = (
    "采购订单号",
    "行号",
    "物料编码",
    "本次送货数量",
    "单价",
    "批号",
    "供应商编码",
    "发件邮箱",
    "预计到货日",
)

DELIVERY_TEMPLATE_ROWS: tuple[tuple[str, ...], ...] = (
    (
        "PO202701888",
        "1",
        "C0603-1UF",
        "500",
        "0.045",
        "HY270112A",
        "V-0888",
        "ship@hongyuan.example",
        "2027-01-12",
    ),
)

_PO_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "po_no": ("采购订单号", "采购单号", "订单号", "单号", "po_no", "pono", "po"),
    "po_line_no": ("行号", "项次", "明细行号", "po_line_no", "line_no", "lineno", "line"),
    "supplier_erp_code": ("供应商编码", "供应商代码", "客商编码", "supplier_erp_code", "supplier_code", "vendor_code"),
    "supplier_name": ("供应商名称", "供应商全称", "供应商", "往来单位", "supplier_name", "vendor_name", "supplier"),
    "sender_email": ("供应商邮箱", "发件邮箱", "邮箱", "电子邮箱", "email", "sender_email", "supplier_email"),
    "item_no": ("物料编码", "料号", "存货编码", "品号", "item_no", "item_code", "sku"),
    "item_name": ("物料名称", "品名", "存货名称", "名称", "item_name", "name"),
    "spec": ("规格型号", "规格", "型号", "spec", "specification"),
    "unit": ("单位", "计量单位", "unit", "uom"),
    "order_qty": ("订单数量", "采购数量", "数量", "order_qty", "qty"),
    "received_qty": ("已收数量", "已收货", "已入库数量", "已交数量", "received_qty"),
    "unit_price": ("单价", "含税单价", "未税单价", "采购单价", "unit_price", "price"),
    "due_date": ("交期", "要求到货日", "预计到货日", "交货日期", "due_date", "eta_date"),
    "buyer_code": ("采购员", "负责采购", "跟单员", "buyer_code", "buyer"),
    "status": ("状态", "订单状态", "status"),
}

_DELIVERY_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "po_no": ("采购订单号", "采购单号", "订单号", "单号", "po_no", "pono", "po"),
    "po_line_no": ("行号", "项次", "明细行号", "po_line_no", "line_no", "lineno", "line"),
    "item_no": ("物料编码", "料号", "存货编码", "品号", "item_no", "item_code", "sku"),
    "req_qty": ("本次送货数量", "送货数量", "申报数量", "发货数量", "实发数量", "数量", "req_qty", "delivery_qty", "qty"),
    "claimed_unit_price": ("单价", "含税单价", "申报单价", "claimed_unit_price", "unit_price", "price"),
    "batch_no": ("批号", "生产批号", "批次", "batch_no", "batch", "lot"),
    "supplier_erp_code": ("供应商编码", "供应商代码", "supplier_erp_code", "supplier_code", "vendor_code"),
    "supplier_name": ("供应商名称", "供应商", "supplier_name", "vendor_name"),
    "sender_email": ("发件邮箱", "供应商邮箱", "邮箱", "sender_email", "email"),
    "eta_date": ("预计到货日", "到货日期", "送货日期", "交期", "eta_date", "due_date"),
}

_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
_PO_TEXT_RE = re.compile(r"\b(PO[0-9A-Za-z-]{4,})\b", re.IGNORECASE)
_QTY_TEXT_RE = re.compile(r"(?:本次送货|送货数量|发货数量|数量|qty)\s*[:：=是为]?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_PRICE_TEXT_RE = re.compile(r"(?:单价|price)\s*[:：=是为]?\s*[¥￥]?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_ITEM_TEXT_RE = re.compile(r"(?:物料编码|料号|item(?:\s*no)?)\s*[:：=是为]?\s*([A-Za-z0-9._/-]{3,32})", re.IGNORECASE)
_LINE_TEXT_RE = re.compile(r"(?:行号|项次|line)\s*[:：=#]?\s*(\d{1,4})", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DATE_RE = re.compile(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b")
_SPREADSHEET_EXTS = frozenset({".xlsx", ".csv", ".tsv", ".txt"})
_BINARY_SAMPLE_EXTS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp"})

_XLSX_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    "</Types>"
)

_XLSX_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/>'
    "</Relationships>"
)

_XLSX_WB_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
    'Target="worksheets/sheet1.xml"/>'
    "</Relationships>"
)


def _col_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _col_letters(idx: int) -> str:
    n = idx + 1
    out: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _clean_header(raw: str) -> str:
    return re.sub(r"\s+", "", raw.replace("\ufeff", "").strip()).lower()


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _safe_zip_read(zf: zipfile.ZipFile, name: str, budget: list[int]) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > MAX_ZIP_ENTRY_BYTES:
        raise ValidationError(f"表格解压内容过大（单文件超过 4 MB）：{name}")
    data = zf.read(name)
    if len(data) > MAX_ZIP_ENTRY_BYTES:
        raise ValidationError(f"表格解压内容过大（单文件超过 4 MB）：{name}")
    budget[0] += len(data)
    if budget[0] > MAX_ZIP_TOTAL_BYTES:
        raise ValidationError("表格解压总大小超过 12 MB 上限")
    return data


def _read_xlsx_shared_strings(zf: zipfile.ZipFile, budget: list[int]) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    raw = _safe_zip_read(zf, "xl/sharedStrings.xml", budget)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValidationError("Excel 共享字符串表损坏，无法读取") from exc
    strings: list[str] = []
    for si in root:
        if _local_tag(si.tag) != "si":
            continue
        texts: list[str] = []
        for elem in si.iter():
            if _local_tag(elem.tag) == "t" and elem.text:
                texts.append(elem.text)
        strings.append("".join(texts))
    return strings


def _extract_sheet_target_from_workbook(zf: zipfile.ZipFile, names: set[str], budget: list[int]) -> str:
    try:
        wb_root = ET.fromstring(_safe_zip_read(zf, "xl/workbook.xml", budget))
        rels_root = ET.fromstring(_safe_zip_read(zf, "xl/_rels/workbook.xml.rels", budget))
    except ET.ParseError:
        return ""
    rel_map: dict[str, str] = {}
    for rel in rels_root:
        if _local_tag(rel.tag) != "Relationship":
            continue
        rid = rel.attrib.get("Id", "")
        target = rel.attrib.get("Target", "").lstrip("/")
        if rid and target:
            rel_map[rid] = target if target.startswith("xl/") else f"xl/{target}"
    for elem in wb_root.iter():
        if _local_tag(elem.tag) != "sheet":
            continue
        rid = next((v for k, v in elem.attrib.items() if _local_tag(k) == "id"), "")
        target = rel_map.get(rid, "")
        if target in names:
            return target
    return ""


def _find_first_sheet_path(zf: zipfile.ZipFile, budget: list[int]) -> str:
    names = set(zf.namelist())
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        target = _extract_sheet_target_from_workbook(zf, names, budget)
        if target:
            return target
    if "xl/worksheets/sheet1.xml" in names:
        return "xl/worksheets/sheet1.xml"
    for name in sorted(names):
        if name.startswith("xl/worksheets/") and name.endswith(".xml"):
            return name
    raise ValidationError("Excel 文件里没有找到工作表")


def _parse_xlsx_cell_value(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t", "")
    if cell_type == "inlineStr":
        return "".join(elem.text or "" for elem in cell.iter() if _local_tag(elem.tag) == "t")
    val_text = ""
    for child in cell:
        if _local_tag(child.tag) == "v" and child.text is not None:
            val_text = child.text
            break
    if cell_type == "s":
        try:
            idx = int(val_text)
        except ValueError:
            return val_text
        return shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
    if cell_type == "b":
        return "true" if val_text == "1" else "false"
    return val_text


def _row_to_dict(headers: list[str], row: list[str]) -> dict[str, str] | None:
    rec: dict[str, str] = {}
    has_data = False
    for idx, hdr in enumerate(headers):
        if not hdr:
            continue
        val = row[idx] if idx < len(row) else ""
        rec[hdr] = val
        if val:
            has_data = True
    return rec if has_data else None


def _rows_from_matrix(matrix: list[list[str]]) -> list[dict[str, str]]:
    cleaned_rows: list[list[str]] = []
    for row in matrix:
        trimmed = [str(cell or "").strip() for cell in row]
        first = next((c for c in trimmed if c), "")
        if first and not first.startswith("#"):
            cleaned_rows.append(trimmed)
    if len(cleaned_rows) < 2:
        return []
    headers = [h.replace("\ufeff", "").strip() for h in cleaned_rows[0]]
    if not any(headers):
        return []
    out: list[dict[str, str]] = []
    for row in cleaned_rows[1 : MAX_IMPORT_ROWS + 1]:
        rec = _row_to_dict(headers, row)
        if rec is not None:
            out.append(rec)
    return out


def _extract_xlsx_row_cells(row_elem: ET.Element, shared_strings: list[str]) -> list[str]:
    sparse: dict[int, str] = {}
    fallback_col = 0
    for cell in row_elem:
        if _local_tag(cell.tag) != "c":
            continue
        ref = cell.attrib.get("r", "")
        m = _CELL_REF_RE.match(ref)
        col = _col_index(m.group(1)) if m else fallback_col
        fallback_col = col + 1
        sparse[col] = _parse_xlsx_cell_value(cell, shared_strings)
    if not sparse:
        return []
    max_col = max(sparse)
    if max_col > 80:
        raise ValidationError("表格列数超过 80 列上限")
    return [sparse.get(i, "") for i in range(max_col + 1)]


def _parse_xlsx_bytes(raw: bytes) -> list[dict[str, str]]:
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValidationError("上传文件超过 2 MB 上限")
    budget = [0]
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw), mode="r")
    except zipfile.BadZipFile as exc:
        raise ValidationError("这不是合法的 .xlsx 表格文件（如果是老版 .xls，请另存为 .xlsx 或 .csv）") from exc
    with zf:
        shared_strings = _read_xlsx_shared_strings(zf, budget)
        sheet_raw = _safe_zip_read(zf, _find_first_sheet_path(zf, budget), budget)
    try:
        root = ET.fromstring(sheet_raw)
    except ET.ParseError as exc:
        raise ValidationError("Excel 工作表 XML 损坏，无法读取") from exc
    matrix: list[list[str]] = []
    for elem in root.iter():
        if _local_tag(elem.tag) != "row":
            continue
        cells = _extract_xlsx_row_cells(elem, shared_strings)
        if cells:
            matrix.append(cells)
        if len(matrix) > MAX_IMPORT_ROWS + 50:
            break
    return _rows_from_matrix(matrix)


def _detect_delimiter(text: str) -> str:
    sample_lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")][:5]
    if not sample_lines:
        return ","
    tabs = sum(ln.count("\t") for ln in sample_lines)
    commas = sum(ln.count(",") for ln in sample_lines)
    return "\t" if tabs > commas else ","


def _parse_delimited_text(text: str) -> list[dict[str, str]]:
    delim = _detect_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    matrix: list[list[str]] = []
    for row in reader:
        matrix.append(row)
        if len(matrix) > MAX_IMPORT_ROWS + 50:
            break
    return _rows_from_matrix(matrix)


def parse_spreadsheet_bytes(raw: bytes, filename: str) -> list[dict[str, str]]:
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValidationError("上传文件超过 2 MB 上限")
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if ext == ".xlsx" or raw.startswith(b"PK\x03\x04"):
        return _parse_xlsx_bytes(raw)
    if ext == ".xls":
        raise ValidationError("暂不支持老版 .xls 二进制格式，请在 Excel 中另存为 .xlsx 或 .csv 后上传")
    return _parse_delimited_text(_decode_text_bytes(raw))


def parse_pasted_table(text: str) -> list[dict[str, str]]:
    if not text.strip():
        return []
    return _parse_delimited_text(text)


def build_csv_template_bytes(headers: tuple[str, ...], rows: tuple[tuple[str, ...], ...]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


def build_xlsx_template_bytes(sheet_name: str, headers: tuple[str, ...], rows: tuple[tuple[str, ...], ...]) -> bytes:
    safe_sheet = xml_escape(re.sub(r"[\[\]:*?/\\]", "_", sheet_name)[:31] or "Sheet1")
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{safe_sheet}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    all_rows = (headers, *rows)
    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(all_rows, start=1):
        cells: list[str] = []
        for c_idx, val in enumerate(row):
            ref = f"{_col_letters(c_idx)}{r_idx}"
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{xml_escape(str(val))}</t></is></c>')
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        "</worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _XLSX_CONTENT_TYPES)
        zf.writestr("_rels/.rels", _XLSX_ROOT_RELS)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", _XLSX_WB_RELS)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def _lookup_field(row: dict[str, str], aliases: tuple[str, ...]) -> str:
    norm_row = {_clean_header(k): str(v or "").strip() for k, v in row.items()}
    for alias in aliases:
        norm_alias = _clean_header(alias)
        if norm_alias in norm_row and norm_row[norm_alias] != "":
            return norm_row[norm_alias]
    return ""


def _parse_date_flexible(raw: str, *, fallback: date) -> date:
    s = raw.strip()
    if not s:
        return fallback
    m = _DATE_RE.search(s)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if re.fullmatch(r"\d{5}(?:\.\d+)?", s):
        serial = int(float(s))
        if 20000 <= serial <= 80000:
            return date(1899, 12, 30) + timedelta(days=serial)
    raise ValidationError(f"无法识别日期格式：{raw!r}")


def _parse_optional_int(raw: str, *, default: int) -> int:
    s = raw.strip()
    if not s:
        return default
    if re.fullmatch(r"\d+\.0+", s):
        s = s.split(".", 1)[0]
    val = int(s)
    if val < 1:
        raise ValueError("must be >= 1")
    return val


def _normalize_po_status(raw: str) -> str:
    s = raw.strip().lower()
    if not s:
        return "open"
    if s in {"open", "未结案", "正常", "进行中", "可收货", "已审核", "执行中"}:
        return "open"
    if s in {"closed", "结案", "已结案", "关闭", "已关闭", "暂停", "作废"}:
        return "closed"
    return s


def _stable_supplier_code(name: str) -> str:
    digest = hashlib.sha256(name.strip().encode("utf-8")).hexdigest()[:6].upper()
    return f"IMP-{digest}"


def parse_po_import_rows(
    rows: list[dict[str, str]],
    *,
    default_db: str = "newnuvo",
    default_due_date: date,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not rows:
        raise ValidationError("没有读到有效的采购订单行（请确保第 1 行是表头，第 2 行起是数据）")
    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    next_line_by_po: dict[str, int] = {}

    for idx, row in enumerate(rows, start=2):
        po_no = _lookup_field(row, _PO_HEADER_ALIASES["po_no"])
        item_no = _lookup_field(row, _PO_HEADER_ALIASES["item_no"])
        order_qty_raw = _lookup_field(row, _PO_HEADER_ALIASES["order_qty"])
        if not po_no or not item_no or not order_qty_raw:
            warnings.append(f"第 {idx} 行缺少采购订单号、物料编码或订单数量，已跳过")
            continue
        try:
            line_raw = _lookup_field(row, _PO_HEADER_ALIASES["po_line_no"])
            if line_raw:
                po_line_no = _parse_optional_int(line_raw, default=1)
                next_line_by_po[po_no] = max(next_line_by_po.get(po_no, 1), po_line_no + 1)
            else:
                po_line_no = next_line_by_po.get(po_no, 1)
                next_line_by_po[po_no] = po_line_no + 1
            order_qty = parse_decimal(order_qty_raw.replace(",", ""), field_name="order_qty")
            recv_raw = _lookup_field(row, _PO_HEADER_ALIASES["received_qty"]) or "0"
            received_qty = parse_decimal(recv_raw.replace(",", ""), field_name="received_qty", allow_zero=True)
            price_raw = _lookup_field(row, _PO_HEADER_ALIASES["unit_price"]) or "0"
            unit_price = parse_decimal(price_raw.replace(",", "").lstrip("¥￥"), field_name="unit_price", allow_zero=True)
            due_val = _parse_date_flexible(_lookup_field(row, _PO_HEADER_ALIASES["due_date"]), fallback=default_due_date)
        except (ValueError, ValidationError) as exc:
            warnings.append(f"第 {idx} 行（{po_no}）数据格式异常已跳过：{exc}")
            continue

        sup_name = _lookup_field(row, _PO_HEADER_ALIASES["supplier_name"])
        sup_code = _lookup_field(row, _PO_HEADER_ALIASES["supplier_erp_code"])
        if not sup_code:
            sup_code = _stable_supplier_code(sup_name or f"SUP-{po_no}")
        if not sup_name:
            sup_name = sup_code

        items.append(
            {
                "db": default_db,
                "po_no": po_no,
                "po_line_no": po_line_no,
                "supplier_erp_code": sup_code,
                "supplier_name": sup_name,
                "sender_email": _lookup_field(row, _PO_HEADER_ALIASES["sender_email"]).lower(),
                "item_no": item_no,
                "item_name": _lookup_field(row, _PO_HEADER_ALIASES["item_name"]) or item_no,
                "spec": _lookup_field(row, _PO_HEADER_ALIASES["spec"]),
                "unit": _lookup_field(row, _PO_HEADER_ALIASES["unit"]) or "PCS",
                "order_qty": format_decimal(order_qty),
                "received_qty": format_decimal(received_qty),
                "unit_price": format_decimal(unit_price),
                "due_date": due_val.isoformat(),
                "buyer_code": _lookup_field(row, _PO_HEADER_ALIASES["buyer_code"]),
                "status": _normalize_po_status(_lookup_field(row, _PO_HEADER_ALIASES["status"])),
            }
        )
    if not items:
        detail = "；".join(warnings[:3]) if warnings else "未找到必填列（采购订单号、物料编码、订单数量）"
        raise ValidationError(f"没有可导入的采购订单：{detail}")
    return items, warnings


def _parse_auth_results_header(header_val: str) -> str:
    low = header_val.lower()
    if not low.strip():
        return "missing"
    for token in ("spf=fail", "spf=softfail", "dkim=fail", "dmarc=fail"):
        if token in low:
            return "fail"
    if "spf=pass" in low or "dkim=pass" in low:
        return "pass"
    if "spf=neutral" in low or "dmarc=none" in low:
        return "neutral"
    if "spf=none" in low:
        return "none"
    return "missing"


def _extract_email_body(msg: Message) -> str:
    plain_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        plain_parts.append(payload.decode(charset, errors="replace"))
                    except LookupError:
                        plain_parts.append(_decode_text_bytes(payload))
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = msg.get_content_charset() or "utf-8"
            try:
                plain_parts.append(payload.decode(charset, errors="replace"))
            except LookupError:
                plain_parts.append(_decode_text_bytes(payload))
        elif isinstance(payload, str):
            plain_parts.append(payload)
    return "\n".join(plain_parts).strip()


def _extract_email_spreadsheet_attachment(msg: Message) -> tuple[str, bytes] | None:
    if not msg.is_multipart():
        return None
    for part in msg.walk():
        fname = part.get_filename() or ""
        ext = ("." + fname.rsplit(".", 1)[-1].lower()) if "." in fname else ""
        if ext in {".xlsx", ".csv", ".tsv"}:
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes) and payload:
                return fname, payload
    return None


def _heuristic_lines_from_text(text: str) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    po_matches = list(_PO_TEXT_RE.finditer(text))
    if not po_matches:
        return lines
    for idx, m in enumerate(po_matches[:10]):
        seg_start = m.start()
        seg_end = po_matches[idx + 1].start() if idx + 1 < len(po_matches) else min(len(text), seg_start + 240)
        seg = text[seg_start:seg_end]
        qty_m = _QTY_TEXT_RE.search(seg)
        if not qty_m:
            continue
        item_m = _ITEM_TEXT_RE.search(seg)
        price_m = _PRICE_TEXT_RE.search(seg)
        line_m = _LINE_TEXT_RE.search(seg)
        lines.append(
            {
                "po_no": m.group(1).upper(),
                "po_line_no": int(line_m.group(1)) if line_m else 1,
                "item_no": item_m.group(1) if item_m else "",
                "req_qty": qty_m.group(1),
                "claimed_unit_price": price_m.group(1) if price_m else "",
                "batch_no": "",
            }
        )
    return lines


def _merge_delivery_meta(meta: dict[str, str], row: dict[str, str], idx: int, warnings: list[str]) -> None:
    for field in ("supplier_erp_code", "supplier_name", "sender_email"):
        if not meta[field]:
            val = _lookup_field(row, _DELIVERY_HEADER_ALIASES[field])
            meta[field] = val.lower() if field == "sender_email" else val
    if not meta["eta_date"]:
        eta_raw = _lookup_field(row, _DELIVERY_HEADER_ALIASES["eta_date"])
        if eta_raw:
            try:
                meta["eta_date"] = _parse_date_flexible(eta_raw, fallback=date(2027, 1, 8)).isoformat()
            except ValidationError:
                warnings.append(f"第 {idx} 行预计到货日无法识别：{eta_raw!r}")


def _build_lines_from_rows(rows: list[dict[str, str]], warnings: list[str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    meta: dict[str, str] = {"supplier_erp_code": "", "supplier_name": "", "sender_email": "", "eta_date": ""}
    lines: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=2):
        po_no = _lookup_field(row, _DELIVERY_HEADER_ALIASES["po_no"])
        qty_raw = _lookup_field(row, _DELIVERY_HEADER_ALIASES["req_qty"])
        if not po_no or not qty_raw:
            warnings.append(f"第 {idx} 行缺少采购订单号或本次送货数量，已跳过")
            continue
        try:
            line_no = _parse_optional_int(_lookup_field(row, _DELIVERY_HEADER_ALIASES["po_line_no"]), default=1)
            qty = parse_decimal(qty_raw.replace(",", ""), field_name="req_qty")
            price_raw = _lookup_field(row, _DELIVERY_HEADER_ALIASES["claimed_unit_price"])
            price_str = (
                format_decimal(parse_decimal(price_raw.replace(",", "").lstrip("¥￥"), field_name="claimed_unit_price", allow_zero=True))
                if price_raw
                else ""
            )
        except (ValueError, ValidationError) as exc:
            warnings.append(f"第 {idx} 行（{po_no}）数值无效已跳过：{exc}")
            continue
        _merge_delivery_meta(meta, row, idx, warnings)
        lines.append(
            {
                "po_no": po_no,
                "po_line_no": line_no,
                "item_no": _lookup_field(row, _DELIVERY_HEADER_ALIASES["item_no"]),
                "req_qty": format_decimal(qty),
                "claimed_unit_price": price_str,
                "batch_no": _lookup_field(row, _DELIVERY_HEADER_ALIASES["batch_no"]),
            }
        )
    return lines, meta


def _find_matching_partner(
    partners: list[PartnerRecord],
    meta: dict[str, str],
    first_snap: PoLineSnapshot | None,
) -> tuple[PartnerRecord | None, str]:
    sup_code = meta.get("supplier_erp_code", "").strip().lower()
    if sup_code:
        found = next((p for p in partners if p.erp_code.lower() == sup_code), None)
        if found is not None:
            return found, ""
    sender = meta.get("sender_email", "").strip().lower()
    if sender:
        found = next((p for p in partners if sender in {e.lower() for e in p.allowed_emails}), None)
        if found is not None:
            return found, ""
    sup_name = meta.get("supplier_name", "").strip()
    if sup_name:
        found = next((p for p in partners if sup_name in p.name or p.name in sup_name), None)
        if found is not None:
            return found, ""
    if first_snap is not None:
        found = next((p for p in partners if p.erp_code == first_snap.supplier_erp_code), None)
        if found is not None:
            return found, f"未填供应商编码，已按订单 {first_snap.po_no} 自动匹配供应商「{found.name}」"
    return None, ""


def _resolve_partner_and_po_defaults(
    lines: list[dict[str, Any]],
    meta: dict[str, str],
    partners: list[PartnerRecord],
    po_lines: list[PoLineSnapshot],
    *,
    default_db: str,
    default_eta: date,
) -> tuple[str, str, str, str, list[str]]:
    po_index = {(p.po_no, p.po_line_no): p for p in po_lines}
    for ln in lines:
        snap = po_index.get((ln["po_no"], int(ln["po_line_no"])))
        if snap is not None and not ln["item_no"]:
            ln["item_no"] = snap.item_no

    first_snap = po_index.get((lines[0]["po_no"], int(lines[0]["po_line_no"]))) if lines else None
    partner, note = _find_matching_partner(partners, meta, first_snap)
    warnings = [note] if note else []
    db = partner.db if partner is not None else default_db
    partner_id = partner.id if partner is not None else ""
    sender_email = meta.get("sender_email", "").strip().lower()
    if not sender_email and partner is not None and partner.allowed_emails:
        sender_email = partner.allowed_emails[0]
    eta_date = meta.get("eta_date") or (first_snap.due_date.isoformat() if first_snap is not None else default_eta.isoformat())
    return db, partner_id, sender_email, eta_date, warnings


def _empty_delivery_state() -> dict[str, Any]:
    return {
        "source_kind": "text",
        "structured_verified": False,
        "email_body_raw": "",
        "email_auth_status": "missing",
        "in_reply_to_po_thread": True,
        "lines": [],
        "meta": {"supplier_erp_code": "", "supplier_name": "", "sender_email": "", "eta_date": ""},
        "warnings": [],
    }


def _parse_eml_message(msg: Message, state: dict[str, Any], *, allow_attachments: bool) -> None:
    _, from_addr = parseaddr(str(msg.get("From", "")))
    state["meta"]["sender_email"] = from_addr.lower()
    state["email_auth_status"] = _parse_auth_results_header(str(msg.get("Authentication-Results", "")))
    state["email_body_raw"] = _extract_email_body(msg)
    subj = str(msg.get("Subject", ""))
    state["in_reply_to_po_thread"] = bool(msg.get("In-Reply-To") or msg.get("References") or _PO_TEXT_RE.search(subj))
    if allow_attachments:
        att = _extract_email_spreadsheet_attachment(msg)
        if att is not None:
            rows = parse_spreadsheet_bytes(att[1], att[0])
            lines, att_meta = _build_lines_from_rows(rows, state["warnings"])
            for k, v in att_meta.items():
                if v and not state["meta"][k]:
                    state["meta"][k] = v
            state["lines"] = lines
            state["structured_verified"] = bool(lines)
            if lines:
                state["source_kind"] = "eml_with_table"
    if not state["lines"]:
        state["lines"] = _heuristic_lines_from_text(f"{subj}\n{state['email_body_raw']}")
        if state["lines"] and allow_attachments:
            state["warnings"].append("邮件没有标准表格附件，已从正文尝试提取送货信息，默认转采购确认")


def _ingest_delivery_source(filename: str, raw_bytes: bytes | None, raw_text: str) -> dict[str, Any]:
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    state = _empty_delivery_state()
    if raw_bytes is not None and ext in _BINARY_SAMPLE_EXTS:
        state["source_kind"] = "binary_sample"
        state["warnings"].append(f"已收到样张文件「{filename}」：离线演示台暂不自动识别图片/PDF，请在表单核对填入采购单号、料号与数量后试跑。")
        state["email_body_raw"] = raw_text.strip()
    elif raw_bytes is not None and (ext == ".eml" or (ext == "" and b"\nFrom:" in raw_bytes[:2048])):
        state["source_kind"] = "eml"
        _parse_eml_message(email.message_from_bytes(raw_bytes, policy=email.policy.default), state, allow_attachments=True)
    elif raw_bytes is not None and (ext in _SPREADSHEET_EXTS or raw_bytes.startswith(b"PK\x03\x04")):
        state["source_kind"] = "spreadsheet"
        rows = parse_spreadsheet_bytes(raw_bytes, filename or "upload.csv")
        state["lines"], state["meta"] = _build_lines_from_rows(rows, state["warnings"])
        state["structured_verified"] = bool(state["lines"])
        state["email_body_raw"] = raw_text.strip()
        state["email_auth_status"] = "pass"
    elif raw_text.strip():
        _ingest_delivery_text(raw_text, state)
    else:
        raise ValidationError("请上传送货单文件（.xlsx/.csv/.eml）或在文本框粘贴内容")
    return state


def _ingest_delivery_text(raw_text: str, state: dict[str, Any]) -> None:
    if re.search(r"^(?:From|Subject|Authentication-Results):", raw_text, re.MULTILINE | re.IGNORECASE):
        state["source_kind"] = "eml_text"
        _parse_eml_message(email.message_from_string(raw_text, policy=email.policy.default), state, allow_attachments=False)
    else:
        rows = parse_pasted_table(raw_text)
        if rows:
            state["source_kind"] = "pasted_table"
            state["lines"], state["meta"] = _build_lines_from_rows(rows, state["warnings"])
            state["structured_verified"] = bool(state["lines"])
            state["email_auth_status"] = "pass"
        else:
            state["source_kind"] = "pasted_email_text"
            state["email_body_raw"] = raw_text.strip()
            em = _EMAIL_RE.search(raw_text)
            if em:
                state["meta"]["sender_email"] = em.group(0).lower()
            state["lines"] = _heuristic_lines_from_text(raw_text)
    if not state["meta"]["eta_date"]:
        dm = _DATE_RE.search(raw_text)
        if dm:
            state["meta"]["eta_date"] = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"


def parse_delivery_import(
    *,
    filename: str = "",
    raw_bytes: bytes | None = None,
    raw_text: str = "",
    partners: list[PartnerRecord],
    po_lines: list[PoLineSnapshot],
    default_db: str = "newnuvo",
    default_eta: date,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ov = overrides or {}
    st = _ingest_delivery_source(filename, raw_bytes, raw_text)
    if ov.get("sender_email"):
        st["meta"]["sender_email"] = str(ov["sender_email"]).strip().lower()
    if ov.get("email_auth_status"):
        st["email_auth_status"] = str(ov["email_auth_status"]).strip().lower()
    if ov.get("in_reply_to_po_thread") is not None:
        st["in_reply_to_po_thread"] = bool(ov["in_reply_to_po_thread"])

    db, partner_id, sender_email, eta_date, extra_warnings = _resolve_partner_and_po_defaults(
        st["lines"], st["meta"], partners, po_lines, default_db=default_db, default_eta=default_eta
    )
    if ov.get("partner_id"):
        partner_id = str(ov["partner_id"]).strip()
    st["warnings"].extend(extra_warnings)
    structured = bool(st["structured_verified"])
    lines = st["lines"]
    payload: dict[str, Any] = {
        "db": db,
        "partner_id": partner_id,
        "source_channel": "email",
        "source_ref": filename or st["source_kind"],
        "sender_email": sender_email,
        "email_auth_status": st["email_auth_status"],
        "in_reply_to_po_thread": st["in_reply_to_po_thread"],
        "structured_template_verified": structured,
        "email_body_raw": st["email_body_raw"],
        "eta_date": eta_date,
        "ai_mode": "none",
        "lines": lines,
    }
    summary = f"识别来源：{filename or st['source_kind']}，明细 {len(lines)} 行" + ("（标准表格）" if structured else "（非标准格式，建议核对）")
    return {"source_kind": st["source_kind"], "parsed_payload": payload, "summary": summary, "warnings": st["warnings"], "can_submit": bool(lines and partner_id)}
