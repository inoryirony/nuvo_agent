#!/usr/bin/env python3
"""
qms_iqc_write.py - Audited QMS IQC Draft Writer (Plan A: post-inspection full entry, 审核=0)
For pilot inspectors: 汪燕玲 (汪艳玲 / .3) and 沈曙光 (沈曙光 / .2).

Subcommands:
  lookup --sku <SKU> [--supplier <kw>] [--qty <N>]
  create --inspector-ding-id <uid> --item-id <商品表.供应商ID> --delivery-no <int> \
         --qty <int> --result <合格|不合格> [--po-no <str>] [--ship-date <YYYY-MM-DD>] \
         [--rohs <不测|合格|不合格|免检>] [--defect-qty <N>] [--defect-desc <str>] \
         [--level <普通|加严|放宽>] [--item-notes-json <json>] [--commit] [--note <str>]
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if __package__:
    from .qmsquery import qms_query as _qms_query
else:
    _QMSQUERY_DIR = str(BASE_DIR / "qmsquery")
    if _QMSQUERY_DIR not in sys.path:
        sys.path.insert(0, _QMSQUERY_DIR)
    import qms_query as _qms_query

WRITE_EXEC_PS1 = BASE_DIR / "qms_iqc_write_exec.ps1"
QMS_EXEC_PS1 = Path(_qms_query.EXEC)
TECH_TPL_DIR = Path(r"\\Zlgl\技术资料\检验模板")
CAT_TPL_DIR = Path(r"\\ZLGL\N-质量管理\数据列表")
SAVE_TXT_DIR = Path(r"\\ZLGL\N-质量管理\数据保存")


def _pilot_config_path() -> Path:
    return Path(
        _qms_query.resolve_qms_path(
            "qms-iqc-pilot.json",
            ("NUVO_QMS_IQC_PILOT_FILE",),
            prefer_parent_if_exists=True,
            parent_dir=str(BASE_DIR),
        )
    )


def load_pilot_inspectors() -> dict[str, dict[str, Any]]:
    cfg = _pilot_config_path()
    if not cfg.is_file():
        return {}
    try:
        data = json.loads(cfg.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    pilots = data.get("pilot_inspectors")
    return dict(pilots) if isinstance(pilots, dict) else {}


PILOT_INSPECTORS: dict[str, dict[str, Any]] = {}

# ── GB/T 2828.1 (ISO 2859-1) Normal Single Sampling Table ──────────────────
# Lot size upper bounds -> code letter for each inspection level
_LOT_BRACKETS = [
    (8,        {"S-1": "A", "S-2": "A", "S-3": "A", "S-4": "A", "I": "A", "II": "A", "III": "B"}),
    (15,       {"S-1": "A", "S-2": "A", "S-3": "A", "S-4": "A", "I": "A", "II": "B", "III": "C"}),
    (25,       {"S-1": "A", "S-2": "A", "S-3": "B", "S-4": "B", "I": "B", "II": "C", "III": "D"}),
    (50,       {"S-1": "A", "S-2": "B", "S-3": "B", "S-4": "C", "I": "C", "II": "D", "III": "E"}),
    (90,       {"S-1": "B", "S-2": "B", "S-3": "C", "S-4": "C", "I": "C", "II": "E", "III": "F"}),
    (150,      {"S-1": "B", "S-2": "B", "S-3": "C", "S-4": "D", "I": "D", "II": "F", "III": "G"}),
    (280,      {"S-1": "B", "S-2": "C", "S-3": "D", "S-4": "E", "I": "E", "II": "G", "III": "H"}),
    (500,      {"S-1": "B", "S-2": "C", "S-3": "D", "S-4": "E", "I": "F", "II": "H", "III": "J"}),
    (1200,     {"S-1": "C", "S-2": "C", "S-3": "E", "S-4": "F", "I": "G", "II": "J", "III": "K"}),
    (3200,     {"S-1": "C", "S-2": "D", "S-3": "E", "S-4": "G", "I": "H", "II": "K", "III": "L"}),
    (10000,    {"S-1": "C", "S-2": "D", "S-3": "F", "S-4": "G", "I": "J", "II": "L", "III": "M"}),
    (35000,    {"S-1": "C", "S-2": "D", "S-3": "F", "S-4": "H", "I": "K", "II": "M", "III": "N"}),
    (150000,   {"S-1": "D", "S-2": "E", "S-3": "G", "S-4": "H", "I": "L", "II": "N", "III": "P"}),
    (500000,   {"S-1": "D", "S-2": "E", "S-3": "G", "S-4": "J", "I": "M", "II": "P", "III": "Q"}),
    (10**12,   {"S-1": "D", "S-2": "E", "S-3": "H", "S-4": "K", "I": "N", "II": "Q", "III": "R"}),
]

_CODE_SAMPLE = {
    "A": 2, "B": 3, "C": 5, "D": 8, "E": 13, "F": 20, "G": 32, "H": 50,
    "J": 80, "K": 125, "L": 200, "M": 315, "N": 500, "P": 800, "Q": 1250, "R": 2000,
}

# Normal inspection AQL -> list of (sample_size, Ac, Re) indexed by code letter A..R
_CODES = "ABCDEFGHJKLMNPQR"
_AQL_NORMAL: dict[str, dict[str, tuple[int, int, int]]] = {
    "0.1":  {"A": (125,0,1), "B": (125,0,1), "C": (125,0,1), "D": (125,0,1), "E": (125,0,1), "F": (125,0,1), "G": (125,0,1), "H": (125,0,1), "J": (125,0,1), "K": (125,0,1), "L": (125,0,1), "M": (500,1,2), "N": (500,1,2), "P": (800,2,3), "Q": (1250,3,4), "R": (2000,5,6)},
    "0.25": {"A": (50,0,1), "B": (50,0,1), "C": (50,0,1), "D": (50,0,1), "E": (50,0,1), "F": (50,0,1), "G": (50,0,1), "H": (50,0,1), "J": (50,0,1), "K": (200,1,2), "L": (200,1,2), "M": (315,2,3), "N": (500,3,4), "P": (800,5,6), "Q": (1250,7,8), "R": (2000,10,11)},
    "0.4":  {"A": (32,0,1), "B": (32,0,1), "C": (32,0,1), "D": (32,0,1), "E": (32,0,1), "F": (32,0,1), "G": (32,0,1), "H": (32,0,1), "J": (125,1,2), "K": (125,1,2), "L": (200,2,3), "M": (315,3,4), "N": (500,5,6), "P": (800,7,8), "Q": (1250,10,11), "R": (2000,14,15)},
    "0.65": {"A": (20,0,1), "B": (20,0,1), "C": (20,0,1), "D": (20,0,1), "E": (20,0,1), "F": (20,0,1), "G": (20,0,1), "H": (80,1,2), "J": (80,1,2), "K": (125,2,3), "L": (200,3,4), "M": (315,5,6), "N": (500,7,8), "P": (800,10,11), "Q": (1250,14,15), "R": (2000,21,22)},
    "1.0":  {"A": (13,0,1), "B": (13,0,1), "C": (13,0,1), "D": (13,0,1), "E": (13,0,1), "F": (13,0,1), "G": (50,1,2), "H": (50,1,2), "J": (80,2,3), "K": (125,3,4), "L": (200,5,6), "M": (315,7,8), "N": (500,10,11), "P": (800,14,15), "Q": (1250,21,22), "R": (1250,21,22)},
    "1.5":  {"A": (8,0,1),  "B": (8,0,1),  "C": (8,0,1),  "D": (8,0,1),  "E": (8,0,1),  "F": (32,1,2), "G": (32,1,2), "H": (50,2,3), "J": (80,3,4), "K": (125,5,6), "L": (200,7,8), "M": (315,10,11), "N": (500,14,15), "P": (800,21,22), "Q": (800,21,22), "R": (800,21,22)},
    "2.5":  {"A": (5,0,1),  "B": (5,0,1),  "C": (5,0,1),  "D": (5,0,1),  "E": (20,1,2), "F": (20,1,2), "G": (32,2,3), "H": (50,3,4), "J": (80,5,6), "K": (125,7,8), "L": (200,10,11), "M": (315,14,15), "N": (500,21,22), "P": (500,21,22), "Q": (500,21,22), "R": (500,21,22)},
    "4.0":  {"A": (3,0,1),  "B": (3,0,1),  "C": (3,0,1),  "D": (13,1,2), "E": (13,1,2), "F": (20,2,3), "G": (32,3,4), "H": (50,5,6), "J": (80,7,8), "K": (125,10,11), "L": (200,14,15), "M": (315,21,22), "N": (315,21,22), "P": (315,21,22), "Q": (315,21,22), "R": (315,21,22)},
    "6.5":  {"A": (2,0,1),  "B": (2,0,1),  "C": (8,1,2),  "D": (8,1,2),  "E": (13,2,3), "F": (20,3,4), "G": (32,5,6), "H": (50,7,8), "J": (80,10,11), "K": (125,14,15), "L": (200,21,22), "M": (200,21,22), "N": (200,21,22), "P": (200,21,22), "Q": (200,21,22), "R": (200,21,22)},
}


def normalize_level_key(raw: str) -> str | None:
    s = (raw or "").strip().upper().replace(" ", "")
    if not s or s in ("/", "不测"):
        return None
    if "全检" in s or "100%" in s:
        return "FULL"
    for k in ("S-1", "S-2", "S-3", "S-4"):
        if k in s or k.replace("-", "") in s:
            return k
    if "III" in s or "Ⅲ" in s:
        return "III"
    if "II" in s or "Ⅱ" in s:
        return "II"
    if "I" in s or "Ⅰ" in s:
        return "I"
    return None


def normalize_aql_key(raw: str) -> str | None:
    s = (raw or "").strip()
    if not s or s == "/":
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    for k in _AQL_NORMAL:
        if abs(float(k) - v) < 1e-6:
            return k
    return None


def format_aql_display(raw: str) -> str:
    s = (raw or "").strip()
    if not s or s == "/":
        return s
    try:
        v = float(s)
        if v == int(v):
            return f"{v:.1f}"
        return str(v)
    except ValueError:
        return s


def compute_aql_sampling(lot_qty: int, level_raw: str, aql_raw: str, force_zero_accept: bool = False) -> tuple[str, str, str]:
    """Return (sample_str, ac_str, re_str) matching VB6 木箱.frm + GB/T 2828.1."""
    lv = normalize_level_key(level_raw)
    if not lv:
        return ("", "", "")
    if lv == "FULL":
        return (str(lot_qty), "0", "1")
    code = "A"
    for hi, mp in _LOT_BRACKETS:
        if lot_qty <= hi:
            code = mp[lv]
            break
    if force_zero_accept:
        n = min(lot_qty, _CODE_SAMPLE[code])
        return (str(n), "0", "1")
    aql = normalize_aql_key(aql_raw)
    if not aql:
        n = min(lot_qty, _CODE_SAMPLE[code])
        return (str(n), "0", "1")
    n, ac, re_val = _AQL_NORMAL[aql][code]
    if n > lot_qty:
        n = lot_qty
    return (str(n), str(ac), str(re_val))


def label16_of(sku: str) -> str:
    return (sku or "").strip().replace("*", "×").replace("/", "_").replace("\\", "_").replace(":", "_")


_winps_env = _qms_query.winps_env


def run_qms_readonly_sql(sql: str) -> list[dict[str, Any]]:
    """Run read-only SELECT against NUVOSQL via shared qms_query.run_sql."""
    default_exec = Path(_qms_query.EXEC)
    exec_script = None if default_exec == QMS_EXEC_PS1 else QMS_EXEC_PS1
    res_list = _qms_query.run_sql(
        [("q1", sql)],
        max_rows=50,
        timeout=20,
        exec_script=exec_script,
    )
    if not res_list:
        return []
    r0 = res_list[0]
    if not r0.get("ok"):
        raise RuntimeError(f"qms_exec.ps1 SQL error: {r0.get('error')}")
    return _qms_query.dicts(r0.get("cols") or [], r0.get("rows") or [])


def sql_escape(s: str) -> str:
    return (s or "").replace("'", "''")


def find_template(sku: str, category: str) -> tuple[str | None, Path | None, list[str]]:
    r"""
    Search template matching VB6 木箱.frm order:
      1. SKU-specific: \\Zlgl\技术资料\检验模板\<Label16>\<Label16>.txt
      2. Category:     \\ZLGL\N-质量管理\数据列表\<分类>.txt
    Returns (source_kind, path, lines[0..127]) or (None, None, []).
    """
    lbl = label16_of(sku)
    candidates: list[tuple[str, Path]] = []
    if lbl:
        candidates.append(("sku", TECH_TPL_DIR / lbl / f"{lbl}.txt"))
    cat = (category or "").strip()
    if cat:
        candidates.append(("category", CAT_TPL_DIR / f"{cat}.txt"))
    for kind, p in candidates:
        try:
            if p.is_file():
                raw = p.read_bytes().decode("gb18030", errors="replace")
                lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                # Pad to at least 128 entries
                if len(lines) < 128:
                    lines.extend([""] * (128 - len(lines)))
                return (kind, p, lines)
        except OSError:
            continue
    return (None, None, [])


_TEMPLATE_SECTIONS_SPEC: tuple[tuple[str, int | None, int, int, tuple[tuple[int, tuple[tuple[int, str], ...]], ...], bool], ...] = (
    ("外观",     None, 1,   2,   ((3, ((4, "外观1_maj"), (5, "外观1_min"))), (6, ((7, "外观2_maj"), (8, "外观2_min"))), (9, ((10, "外观3_maj"), (11, "外观3_min"))), (12, ((13, "外观4_maj"), (14, "外观4_min")))), False),
    ("尺寸",     None, 16,  17,  ((18, ((19, "尺寸1_maj"), (20, "尺寸1_min"))), (21, ((22, "尺寸2_maj"), (23, "尺寸2_min"))), (24, ((25, "尺寸3_maj"), (26, "尺寸3_min"))), (27, ((28, "尺寸4_maj"), (29, "尺寸4_min")))), False),
    ("电性能",   None, 31,  32,  ((33, ((34, "电性能1_maj"), (35, "电性能1_min"))), (36, ((37, "电性能2_maj"), (38, "电性能2_min"))), (39, ((40, "电性能3_maj"), (41, "电性能3_min"))), (42, ((43, "电性能4_maj"), (44, "电性能4_min")))), False),
    ("抗电强度", None, 46,  47,  ((48, ((49, "抗电1_cri"),)), (50, ((51, "抗电2_cri"),)), (52, ((53, "抗电3_cri"),)), (54, ((55, "抗电4_cri"),))), True),
    ("材质",     None, 57,  58,  ((59, ((60, "材质1_maj"), (61, "材质1_min"))), (62, ((63, "材质2_maj"), (64, "材质2_min")))), False),
    ("可焊性",   None, 66,  67,  ((68, ((69, "可焊1_maj"), (70, "可焊1_min"))), (71, ((72, "可焊2_maj"), (73, "可焊2_min")))), False),
    ("表面镀层", None, 75,  76,  ((77, ((78, "镀层1_maj"), (79, "镀层1_min"))), (80, ((81, "镀层2_maj"), (82, "镀层2_min")))), False),
    ("环保特性", None, 84,  85,  ((86, ((87, "环保1_maj"),)), (88, ((89, "环保2_maj"), (90, "环保2_min")))), False),
    ("备用1",    91,   92,  93,  ((94, ((95, "备用1_1_maj"), (96, "备用1_1_min"))), (97, ((98, "备用1_2_maj"), (99, "备用1_2_min")))), False),
    ("备用2",    100,  101, 102, ((103, ((104, "备用2_1_maj"), (105, "备用2_1_min"))), (107, ((108, "备用2_2_maj"), (109, "备用2_2_min")))), False),
)

VALID_ITEM_OVERRIDE_KEYS: tuple[str, ...] = tuple(
    key
    for _, _, _, _, slots_spec, _ in _TEMPLATE_SECTIONS_SPEC
    for _, cell_specs in slots_spec
    for _, key in cell_specs
)
_VALID_ITEM_OVERRIDE_KEY_SET: frozenset[str] = frozenset(VALID_ITEM_OVERRIDE_KEYS)


def validate_item_overrides(raw: Any) -> dict[str, str]:
    """Validate item_notes override dict against exact render_155_txt_lines keys."""
    if not isinstance(raw, dict):
        raise ValueError("item_notes 必须为字符串键值 JSON 对象")
    invalid_keys: list[str] = []
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("item_notes 的键和值必须全部为字符串")
        if k not in _VALID_ITEM_OVERRIDE_KEY_SET:
            invalid_keys.append(k)
            continue
        norm_v = v.replace("\r", " ").replace("\n", " ").strip()
        for ch in _FORBIDDEN_IQC_LINE_CHARS:
            if ch in norm_v:
                raise ValueError(f"item_notes[{k!r}] 包含非法控制字符 {ch!r}")
        cleaned[k] = norm_v
    if invalid_keys:
        raise ValueError(
            f"item_notes 包含未知子项 key：{', '.join(invalid_keys)}；"
            "请严格使用 lookup 返回的 template_summary.sections[].slots[].cells[].key。"
        )
    return cleaned


def inspect_template_summary(
    tpl_lines: list[str],
    lot_qty: int,
    item_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Summarize active sections, items, editable cell slots, AQL sampling, and complexity."""
    overrides = item_overrides or {}

    def _g(i: int) -> str:
        return tpl_lines[i].strip() if i < len(tpl_lines) else ""

    active = []
    max_sample = 0
    complex_sections = []
    for name, title_i, lv_i, aql_i, slots_spec, zero_ac in _TEMPLATE_SECTIONS_SPEC:
        lv = _g(lv_i)
        aql = _g(aql_i)
        items: list[str] = []
        slots: list[dict[str, Any]] = []
        for item_i, cell_specs in slots_spec:
            item_text = _g(item_i)
            if not item_text or item_text == "/":
                continue
            items.append(item_text)
            cells: list[dict[str, Any]] = []
            for val_i, override_key in cell_specs:
                if override_key in overrides:
                    cells.append({
                        "key": override_key,
                        "value": overrides[override_key],
                        "overridden": True,
                    })
                else:
                    cells.append({
                        "key": override_key,
                        "value": _g(val_i),
                    })
            slots.append({"item": item_text, "cells": cells})
        if not lv and not items:
            continue
        n_s, ac_s, re_s = compute_aql_sampling(lot_qty, lv, aql, force_zero_accept=zero_ac)
        if n_s.isdigit():
            max_sample = max(max_sample, int(n_s))
        section_entry: dict[str, Any] = {
            "section": name,
            "level": lv,
            "aql": format_aql_display(aql) if aql else "",
            "sample": n_s,
            "ac": ac_s,
            "re": re_s,
            "items": items,
            "slots": slots,
        }
        if title_i is not None:
            title_val = _g(title_i)
            if title_val:
                section_entry["title"] = title_val
        active.append(section_entry)
        if name in ("电性能", "抗电强度", "可焊性") and (lv or items):
            complex_sections.append(name)

    std_code = _g(111)
    equipment = _g(113) or "/"
    return {
        "standard": f"NK-QJ-16-{std_code}" if std_code and not std_code.startswith("NK-QJ-16-") else (std_code or "NK-QJ-16-"),
        "equipment": equipment,
        "recommended_sample_qty": max_sample if max_sample > 0 else min(lot_qty, 5),
        "sections": active,
        "has_complex_sections": len(complex_sections) > 0,
        "complex_sections": complex_sections,
    }



_FORBIDDEN_IQC_LINE_CHARS = ("\r", "\n", "\x00", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")


def validate_iqc_invariants(
    *,
    qty: int,
    sample_qty: float,
    defect_qty: float,
    result: str,
    defect_desc: str,
) -> None:
    """Fail-closed invariant check for IQC inspection quantities & verdict."""
    if isinstance(qty, bool) or qty <= 0:
        raise ValueError(f"送货数量 qty 必须为正整数（当前: {qty}）")
    if isinstance(sample_qty, bool) or sample_qty <= 0 or sample_qty > qty:
        raise ValueError(f"抽检数 sample_qty ({sample_qty}) 必须在 1..{qty} 范围内")
    if isinstance(defect_qty, bool) or defect_qty < 0 or defect_qty > qty:
        raise ValueError(f"不良数 defect_qty ({defect_qty}) 必须在 0..{qty} 范围内")
    if result not in ("合格", "不合格"):
        raise ValueError(f"检验结果仅允许 '合格' 或 '不合格'（当前: {result!r}）")
    if result == "不合格":
        if defect_qty <= 0:
            raise ValueError("判定「不合格」时必须填写缺陷数（defect_qty > 0）")
        if not (defect_desc or "").strip():
            raise ValueError("判定「不合格」时必须填写不合格内容描述（defect_desc）")
    else:
        if defect_qty != 0:
            raise ValueError("判定「合格」时缺陷数须为 0")


def validate_155_txt_roundtrip(
    lines: list[str],
    expected_fields: dict[int, str] | None = None,
    *,
    encoding: str = "gbk",
) -> bytes:
    """Strict 155-line positional template encode->decode round-trip verification.

    expected_fields uses 1-based line numbers (matching QMS client form rows).
    Returns exact encoded CRLF bytes ready for atomic write.
    """
    if len(lines) != 155:
        raise ValueError(f"QMS IQC 检验单必须严格为 155 行，实际 {len(lines)} 行")
    for idx, line in enumerate(lines, 1):
        if not isinstance(line, str):
            raise ValueError(f"第 {idx} 行不是字符串: {type(line).__name__}")
        for ch in _FORBIDDEN_IQC_LINE_CHARS:
            if ch in line:
                raise ValueError(f"第 {idx} 行包含非法换行/控制字符 {ch!r}，可能导致后续行整体错位")
    text = "\r\n".join(lines) + "\r\n"
    try:
        raw = text.encode(encoding, errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError(f"QMS IQC 检验单包含无法用 {encoding} 严格编码的字符: {exc}") from exc
    decoded = raw.decode(encoding, errors="strict")
    if not decoded.endswith("\r\n"):
        raise ValueError("编码回读缺少末尾 CRLF")
    roundtrip_lines = decoded[:-2].split("\r\n")
    if len(roundtrip_lines) != 155:
        raise ValueError(f"编码回读行数漂移: 期望 155，实际 {len(roundtrip_lines)}")
    if roundtrip_lines != list(lines):
        raise ValueError("编码回读内容与原始 155 行不一致")
    for line_no, expected in (expected_fields or {}).items():
        if not (1 <= line_no <= 155):
            raise ValueError(f"expected_fields 行号越界: {line_no}")
        actual = roundtrip_lines[line_no - 1]
        if actual != expected:
            raise ValueError(f"第 {line_no} 行校验失败: 期望 {expected!r}，实际 {actual!r}")
    return raw


def render_155_txt_lines(
    tpl: list[str],
    *,
    level: str,
    delivery_no: int,
    po_no: str,
    seq_no_placeholder: str,
    item_name: str,
    spec: str,
    supplier: str,
    qty: int,
    sku: str,
    inspector: str,
    ship_date: str,
    result: str,
    rohs_result: str,
    defect_desc: str,
    item_overrides: dict[str, str] | None = None,
    confirm_name: str = "",
    confirm_date: str = "",
    remark: str = "",
) -> tuple[list[str], int]:
    """
    Build exact 147-line list matching 木箱.frm Sub 文件() (L6999-7023).
    Returns (lines_147, computed_max_sample_qty).
    """
    overrides = item_overrides or {}

    def g(i: int) -> str:
        return tpl[i].strip() if i < len(tpl) else ""

    def item_or_slash(i: int) -> str:
        v = g(i)
        return v if v else "/"

    def res_val(i: int, override_key: str) -> str:
        if override_key in overrides:
            return str(overrides[override_key]).replace("\r", " ").replace("\n", " ").strip()
        return g(i)

    # Compute AQL for all 10 sections
    s1_lv, s1_aql = g(1), format_aql_display(g(2))
    s1_n, s1_ac, s1_re = compute_aql_sampling(qty, s1_lv, g(2))

    s2_lv, s2_aql = g(16), g(17)
    s2_n, s2_ac, s2_re = compute_aql_sampling(qty, s2_lv, g(17))

    s3_lv, s3_aql = g(31), format_aql_display(g(32)) if g(32) else ""
    s3_n, s3_ac, s3_re = compute_aql_sampling(qty, s3_lv, g(32))

    s4_lv, s4_aql = g(46), format_aql_display(g(47)) if g(47) else ""
    s4_n, s4_ac, s4_re = compute_aql_sampling(qty, s4_lv, g(47), force_zero_accept=bool(s4_lv))

    s5_lv, s5_aql = g(57), g(58)
    s5_n, s5_ac, s5_re = compute_aql_sampling(qty, s5_lv, g(58))

    s6_lv, s6_aql = g(66), g(67)
    s6_n, s6_ac, s6_re = compute_aql_sampling(qty, s6_lv, g(67))

    s7_lv, s7_aql = g(75), g(76)
    s7_n, s7_ac, s7_re = compute_aql_sampling(qty, s7_lv, g(76))

    s8_lv, s8_aql = g(84), g(85)
    if s8_lv == "不测":
        s8_n, s8_ac, s8_re, s8_aql = "0", "", "", "/"
    elif not s8_lv:
        s8_n = rohs_result if rohs_result else "不测"
        s8_ac, s8_re = "", ""
    else:
        s8_n, s8_ac, s8_re = compute_aql_sampling(qty, s8_lv, g(85))

    s9_title, s9_lv, s9_aql = g(91), g(92), g(93)
    s9_n, s9_ac, s9_re = compute_aql_sampling(qty, s9_lv, g(93)) if s9_lv else ("", "", "")

    s10_title, s10_lv, s10_aql = g(100), g(101), g(102)
    s10_n, s10_ac, s10_re = compute_aql_sampling(qty, s10_lv, g(102)) if s10_lv else ("", "", "")

    std_raw = g(111)
    std_line = std_raw if std_raw.startswith("NK-QJ-16-") else f"NK-QJ-16-{std_raw}"
    equip_line = g(113) or "/"

    out: list[str] = [
        # [0..11] Header（客户端按顺序取值：检验标准=7、来料数=8、抽样数=9、物料编码=10、量具=11，
        # 中间不得留空行，否则后面所有栏目整体错位一格）
        level,                      # 0  级别
        str(delivery_no),           # 1  送货单号
        po_no,                      # 2  订单号
        seq_no_placeholder,         # 3  记录编号（PS1 注入真实序号）
        item_name,                  # 4  物料名
        spec,                       # 5  型号规格
        supplier,                   # 6  供应商
        std_line,                   # 7  检验标准 NK-QJ-16-xx
        str(qty),                   # 8  来料数
        "见抽样方案",                 # 9  抽样数
        sku,                        # 10 物料编码
        equip_line,                 # 11 量具/测试设备

        # [12..28] Section 1: 外观
        s1_lv, s1_n, s1_aql,                                      # 12,13,14
        item_or_slash(3),  res_val(4, "外观1_maj"), res_val(5, "外观1_min"),   # 15,16,17
        f"Ac:{s1_ac}",                                            # 18
        item_or_slash(6),  res_val(7, "外观2_maj"), res_val(8, "外观2_min"),   # 19,20,21
        item_or_slash(9),  res_val(10, "外观3_maj"), res_val(11, "外观3_min"), # 22,23,24
        f"Re:{s1_re}",                                            # 25
        item_or_slash(12), res_val(13, "外观4_maj"), res_val(14, "外观4_min"), # 26,27,28

        # [29..45] Section 2: 尺寸
        s2_lv, s2_n, s2_aql,                                      # 29,30,31
        item_or_slash(18), res_val(19, "尺寸1_maj"), res_val(20, "尺寸1_min"), # 32,33,34
        f"Ac:{s2_ac}",                                            # 35
        item_or_slash(21), res_val(22, "尺寸2_maj"), res_val(23, "尺寸2_min"), # 36,37,38
        item_or_slash(24), res_val(25, "尺寸3_maj"), res_val(26, "尺寸3_min"), # 39,40,41
        item_or_slash(27), res_val(28, "尺寸4_maj"), res_val(29, "尺寸4_min"), # 42,43,44
        f"Re:{s2_re}",                                            # 45

        # [46..62] Section 3: 电性能
        s3_lv, s3_n, s3_aql,                                      # 46,47,48
        item_or_slash(33), res_val(34, "电性能1_maj"), res_val(35, "电性能1_min"), # 49,50,51
        f"Ac:{s3_ac}",                                            # 52
        item_or_slash(36), res_val(37, "电性能2_maj"), res_val(38, "电性能2_min"), # 53,54,55
        item_or_slash(39), res_val(40, "电性能3_maj"), res_val(41, "电性能3_min"), # 56,57,58
        item_or_slash(42), res_val(43, "电性能4_maj"), res_val(44, "电性能4_min"), # 59,60,61
        f"Re:{s3_re}",                                            # 62

        # [63..75] Section 4: 抗电强度
        s4_lv, s4_n, s4_aql,                                      # 63,64,65
        item_or_slash(48), res_val(49, "抗电1_cri"),              # 66,67
        f"Ac:{s4_ac}",                                            # 68
        item_or_slash(50), res_val(51, "抗电2_cri"),              # 69,70
        item_or_slash(52), res_val(53, "抗电3_cri"),              # 71,72
        item_or_slash(54), res_val(55, "抗电4_cri"),              # 73,74
        f"Re:{s4_re}",                                            # 75

        # [76..86] Section 5: 材质
        s5_lv, s5_n, s5_aql,                                      # 76,77,78
        item_or_slash(59), res_val(60, "材质1_maj"), res_val(61, "材质1_min"), # 79,80,81
        f"Ac:{s5_ac}",                                            # 82
        item_or_slash(62), res_val(63, "材质2_maj"), res_val(64, "材质2_min"), # 83,84,85
        f"Re:{s5_re}",                                            # 86

        # [87..97] Section 6: 可焊性
        s6_lv, s6_n, s6_aql,                                      # 87,88,89
        item_or_slash(68), res_val(69, "可焊1_maj"), res_val(70, "可焊1_min"), # 90,91,92
        f"Ac:{s6_ac}",                                            # 93
        item_or_slash(71), res_val(72, "可焊2_maj"), res_val(73, "可焊2_min"), # 94,95,96
        f"Re:{s6_re}",                                            # 97

        # [98..108] Section 7: 表面镀层
        s7_lv, s7_n, s7_aql,                                      # 98,99,100
        item_or_slash(77), res_val(78, "镀层1_maj"), res_val(79, "镀层1_min"), # 101,102,103
        f"Ac:{s7_ac}",                                            # 104
        item_or_slash(80), res_val(81, "镀层2_maj"), res_val(82, "镀层2_min"), # 105,106,107
        f"Re:{s7_re}",                                            # 108

        # [109..118] Section 8: 环保特性
        s8_lv, s8_n, s8_aql,                                      # 109,110,111
        item_or_slash(86), res_val(87, "环保1_maj"),              # 112,113
        f"Ac:{s8_ac}",                                            # 114
        item_or_slash(88), res_val(89, "环保2_maj"), res_val(90, "环保2_min"), # 115,116,117
        f"Re:{s8_re}",                                            # 118

        # [119..130] Section 9: 备用1
        s9_title, s9_lv, s9_n, s9_aql,                            # 119,120,121,122
        item_or_slash(94), res_val(95, "备用1_1_maj"), res_val(96, "备用1_1_min"), # 123,124,125
        f"Ac:{s9_ac}",                                            # 126
        item_or_slash(97), res_val(98, "备用1_2_maj"), res_val(99, "备用1_2_min"), # 127,128,129
        f"Re:{s9_re}",                                            # 130

        # [131..142] Section 10: 备用2
        s10_title, s10_lv, s10_n, s10_aql,                        # 131,132,133,134
        item_or_slash(103), res_val(104, "备用2_1_maj"), res_val(105, "备用2_1_min"), # 135,136,137
        f"Ac:{s10_ac}",                                           # 138
        item_or_slash(107), res_val(108, "备用2_2_maj"), res_val(109, "备用2_2_min"), # 139,140,141
        f"Re:{s10_re}",                                           # 142

        # Footer：不合格内容 / 检验员 / 检验日期 / 检验结果 / 确认人 / 确认日期
        # （与客户端自建单据一致：第 147 行是勾选后的检验结果，缺这一行会让确认人/确认日期整体上移）
        (defect_desc or "").replace("\r", " ").replace("\n", " ").strip(),  # 143 不合格内容
        inspector,                                                          # 144 检验员
        ship_date,                                                          # 145 检验日期
        ("     √合格   不合格" if (result or "").strip() == "合格" else "     合格   √不合格"),  # 146 检验结果
        confirm_name or "",                                                 # 147 确认人（审核时填）
        confirm_date or "",                                                 # 148 确认日期
    ]
    # 客户端表单共 155 个取值格，补齐到 155 行，多出的一格落在最末尾（客户端补空位）
    while len(out) < 155:
        out.append("")
    if len(out) != 155:
        raise ValueError(f"expected 155 lines, got {len(out)}")

    # 备注栏：客户端检验单底部「备注」第 1 行 = 第 136 行（index 135，与手工建单一一致）。
    # 版本号、厂家生产周期这类补充文字统一写这一格，不再塞进检验项或不合格内容。
    remark = (remark or "").replace("\r", " ").replace("\n", " ").strip()
    if remark:
        out[135] = remark

    # Sanitize: strip embedded linebreaks/control chars from rendered fields
    for ch in _FORBIDDEN_IQC_LINE_CHARS:
        out = [x.replace(ch, " ") for x in out]

    expected_verdict = "     √合格   不合格" if (result or "").strip() == "合格" else "     合格   √不合格"
    validate_155_txt_roundtrip(
        out,
        {
            1: level,
            2: str(delivery_no),
            3: po_no,
            4: seq_no_placeholder,
            9: str(qty),
            11: sku,
            145: inspector,
            146: ship_date,
            147: expected_verdict,
        },
    )

    nums = [int(x) for x in (s1_n, s2_n, s3_n, s4_n, s5_n, s6_n, s7_n, s9_n, s10_n) if x.isdigit()]
    max_n = max(nums) if nums else min(qty, 5)
    return (out, max_n)


# Backwards-compatible alias for existing callers/tests
render_147_txt_lines = render_155_txt_lines


DEFAULT_SUPPLIER_CODE_MAP = os.environ.get(
    "QMS_SUPPLIER_CODE_MAP",
    r"D:\work\erp-state\qms-supplier-code-map.json",
)


def _norm_sql_code_expr(col: str) -> str:
    return f"LTRIM(RTRIM(REPLACE(REPLACE(ISNULL({col},N''),CHAR(13),N''),CHAR(10),N'')))"


def _norm_sql_name_expr(col: str) -> str:
    return _norm_sql_code_expr(col)


def _norm_supplier_text(val: Any) -> str:
    return str(val or "").replace("\r", "").replace("\n", "").strip()


def _escape_sql_like(s: str) -> str:
    escaped = (s or "").replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
    return sql_escape(escaped)


def _resolve_unique_supplier_name_by_query(raw: str) -> tuple[str, list[str]]:
    """Resolve supplier name/code/jianpin uniquely against NUVOSQL.dbo.供应商表."""
    q = _norm_supplier_text(raw)
    if not q:
        return ("", [])
    esc = sql_escape(q)
    esc_lower = sql_escape(q.lower())
    exact_sql = (
        f"SELECT DISTINCT {_norm_sql_name_expr('供应商名称')} AS name "
        f"FROM NUVOSQL.dbo.供应商表 "
        f"WHERE {_norm_sql_name_expr('供应商名称')} = N'{esc}' "
        f"OR {_norm_sql_code_expr('供应商编号')} = N'{esc}' "
        f"OR LOWER(LTRIM(RTRIM(ISNULL(简拼,N'')))) = N'{esc_lower}'"
    )
    rows = run_qms_readonly_sql(exact_sql)
    names = list(dict.fromkeys(_norm_supplier_text(r.get("name")) for r in rows if _norm_supplier_text(r.get("name"))))
    if len(names) == 1:
        return (names[0], names)
    if len(names) > 1:
        return ("", names)
    if len(q) >= 2:
        like_esc = _escape_sql_like(q)
        like_sql = (
            f"SELECT DISTINCT TOP 10 {_norm_sql_name_expr('供应商名称')} AS name "
            f"FROM NUVOSQL.dbo.供应商表 "
            f"WHERE {_norm_sql_name_expr('供应商名称')} LIKE N'%{like_esc}%'"
        )
        rows = run_qms_readonly_sql(like_sql)
        names = list(dict.fromkeys(_norm_supplier_text(r.get("name")) for r in rows if _norm_supplier_text(r.get("name"))))
        if len(names) == 1:
            return (names[0], names)
        return ("", names)
    return ("", [])


def _supplier_matches_existing(
    supplier_arg: str,
    existing_name: str,
    existing_code: str,
    existing_jp: str,
) -> bool:
    q = _norm_supplier_text(supplier_arg)
    if not q:
        return True
    q_low = q.lower()
    if q_low == existing_name.lower():
        return True
    if existing_code and q_low == existing_code.lower():
        return True
    if existing_jp and q_low == existing_jp.lower():
        return True
    resolved, _ = _resolve_unique_supplier_name_by_query(q)
    return bool(resolved and resolved == existing_name)


def _resolve_unique_supplier_name_by_jp(jp: str) -> str:
    jp_norm = (jp or "").strip().lower()
    if not jp_norm:
        return ""
    sql = (
        f"SELECT DISTINCT {_norm_sql_name_expr('供应商名称')} AS name "
        f"FROM NUVOSQL.dbo.供应商表 "
        f"WHERE LOWER(LTRIM(RTRIM(ISNULL(简拼,N'')))) = N'{sql_escape(jp_norm)}'"
    )
    rows = run_qms_readonly_sql(sql)
    names = list(dict.fromkeys(_norm_supplier_text(r.get("name")) for r in rows if _norm_supplier_text(r.get("name"))))
    return names[0] if len(names) == 1 else ""


def _load_supplier_code_map(map_path: str) -> dict[str, Any]:
    path = (map_path or DEFAULT_SUPPLIER_CODE_MAP).strip()
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        raw = data.get("erp_to_qms") if isinstance(data, dict) else {}
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _probe_template_shares() -> tuple[bool, bool]:
    tech_ok = False
    cat_ok = False
    try:
        tech_ok = TECH_TPL_DIR.is_dir()
    except OSError:
        tech_ok = False
    try:
        cat_ok = CAT_TPL_DIR.is_dir()
    except OSError:
        cat_ok = False
    return tech_ok, cat_ok


def cmd_lookup(args: argparse.Namespace) -> int:
    sku = (args.sku or "").strip()
    if not sku:
        print(json.dumps({"ok": False, "error": "missing --sku"}, ensure_ascii=False))
        return 2
    qty = args.qty if args.qty and args.qty > 0 else 100
    erp_sup_code = (getattr(args, "supplier_code", "") or "").strip()

    # Strict primary-key resolution path (zero regex, zero LIKE fallback)
    if erp_sup_code:
        code_map = _load_supplier_code_map(getattr(args, "supplier_code_map", ""))
        mapped = code_map.get(erp_sup_code)
        pinned_name = ""
        map_used = False
        if isinstance(mapped, str) and mapped.strip():
            qms_code = mapped.strip()
            map_used = True
        elif isinstance(mapped, dict) and str(mapped.get("qms_code") or "").strip():
            qms_code = str(mapped["qms_code"]).strip()
            pinned_name = str(mapped.get("qms_name") or "").strip()
            map_used = True
        else:
            qms_code = erp_sup_code

        sup_where = f"{_norm_sql_code_expr('供应商编号')} = N'{sql_escape(qms_code)}'"
        if pinned_name:
            sup_where += f" AND {_norm_sql_name_expr('供应商名称')} = N'{sql_escape(_norm_supplier_text(pinned_name))}'"
        sup_rows = run_qms_readonly_sql(
            "SELECT id, "
            f"{_norm_sql_code_expr('供应商编号')} AS code, "
            f"{_norm_sql_name_expr('供应商名称')} AS name, "
            "LOWER(LTRIM(RTRIM(ISNULL(简拼,N'')))) AS jp "
            f"FROM NUVOSQL.dbo.供应商表 WHERE {sup_where}"
        )
        if not sup_rows:
            print(json.dumps({
                "ok": True,
                "resolution_status": "missing_supplier_code",
                "erp_supplier_code": erp_sup_code,
                "qms_supplier_code": qms_code,
                "map_used": map_used,
                "query_sku": sku,
                "query_qty": qty,
                "count": 0,
                "items": [],
            }, ensure_ascii=False, indent=2))
            return 0

        qms_names = list(
            dict.fromkeys(_norm_supplier_text(r.get("name")) for r in sup_rows if _norm_supplier_text(r.get("name")))
        )
        if len(qms_names) > 1 and not pinned_name:
            print(json.dumps({
                "ok": True,
                "resolution_status": "ambiguous_supplier_code",
                "erp_supplier_code": erp_sup_code,
                "qms_supplier_code": qms_code,
                "candidates": qms_names,
                "qms_supplier_names": qms_names,
                "map_used": map_used,
                "query_sku": sku,
                "query_qty": qty,
                "count": 0,
                "items": [],
            }, ensure_ascii=False, indent=2))
            return 0
        name_cond = ""
        jp_cond = ""
        unique_jp = ""
        if len(qms_names) == 1:
            name_cond = f" OR {_norm_sql_name_expr('供应商名称')} = N'{sql_escape(qms_names[0])}'"
            sup_jps = list(
                dict.fromkeys(str(r.get("jp") or "").strip().lower() for r in sup_rows if str(r.get("jp") or "").strip())
            )
            if len(sup_jps) == 1:
                jp_resolved = _resolve_unique_supplier_name_by_jp(sup_jps[0])
                if jp_resolved == qms_names[0]:
                    unique_jp = sup_jps[0]
                    jp_cond = (
                        f" OR (LTRIM(RTRIM(ISNULL(供应商编号,N''))) = N''"
                        f" AND {_norm_sql_name_expr('供应商名称')} = N''"
                        f" AND LOWER(LTRIM(RTRIM(ISNULL(简拼,N'')))) = N'{sql_escape(unique_jp)}')"
                    )
        item_sql = (
            "SELECT TOP 20 供应商ID AS item_id, RTRIM(ISNULL(物料编码,N'')) AS sku, "
            "RTRIM(ISNULL(物料名称,N'')) AS item_name, RTRIM(ISNULL(型号规格,N'')) AS spec, "
            f"{_norm_sql_code_expr('供应商编号')} AS supplier_code, "
            f"{_norm_sql_name_expr('供应商名称')} AS supplier, RTRIM(ISNULL(分类,N'')) AS category, "
            "CAST(停用 AS int) AS disabled "
            f"FROM NUVOSQL.dbo.商品表 WHERE 停用 = 0 AND 物料编码 = N'{sql_escape(sku)}' "
            f"AND ({_norm_sql_code_expr('供应商编号')} = N'{sql_escape(qms_code)}'{name_cond}{jp_cond}) "
            "ORDER BY 供应商ID DESC"
        )
        rows = run_qms_readonly_sql(item_sql)
        if not rows:
            if getattr(args, "allow_sku_fallback", False) and len(qms_names) == 1:
                sup_cond = f"{_norm_sql_code_expr('供应商编号')} = N'{sql_escape(qms_code)}'{name_cond}{jp_cond}"
                dis_sql = (
                    "SELECT TOP 1 供应商ID AS item_id "
                    "FROM NUVOSQL.dbo.商品表 "
                    f"WHERE ISNULL(停用, 0) <> 0 AND 物料编码 = N'{sql_escape(sku)}' "
                    f"AND ({sup_cond})"
                )
                if run_qms_readonly_sql(dis_sql):
                    print(json.dumps({
                        "ok": True,
                        "resolution_status": "item_disabled",
                        "erp_supplier_code": erp_sup_code,
                        "qms_supplier_code": qms_code,
                        "qms_supplier_names": qms_names,
                        "map_used": map_used,
                        "query_sku": sku,
                        "query_qty": qty,
                        "count": 0,
                        "items": [],
                    }, ensure_ascii=False, indent=2))
                    return 0

                fb_sql = (
                    "SELECT TOP 21 供应商ID AS item_id, RTRIM(ISNULL(物料编码,N'')) AS sku, "
                    "RTRIM(ISNULL(物料名称,N'')) AS item_name, RTRIM(ISNULL(型号规格,N'')) AS spec, "
                    f"{_norm_sql_code_expr('供应商编号')} AS supplier_code, "
                    f"{_norm_sql_name_expr('供应商名称')} AS supplier, RTRIM(ISNULL(分类,N'')) AS category, "
                    "CAST(停用 AS int) AS disabled "
                    f"FROM NUVOSQL.dbo.商品表 WHERE 停用 = 0 AND 物料编码 = N'{sql_escape(sku)}' "
                    "ORDER BY 供应商ID DESC"
                )
                fb_rows = run_qms_readonly_sql(fb_sql)
                if fb_rows:
                    if len(fb_rows) > 20:
                        print(json.dumps({
                            "ok": True,
                            "resolution_status": "ambiguous_item_record",
                            "truncated": True,
                            "erp_supplier_code": erp_sup_code,
                            "qms_supplier_code": qms_code,
                            "qms_supplier_names": qms_names,
                            "map_used": map_used,
                            "query_sku": sku,
                            "query_qty": qty,
                            "count": 0,
                            "items": [],
                        }, ensure_ascii=False, indent=2))
                        return 0
                    tech_ok, cat_ok = _probe_template_shares()
                    fb_enriched = []
                    cat_unreachable = False
                    if tech_ok:
                        for r in fb_rows:
                            entry = dict(r)
                            kind, path, tpl = find_template(r.get("sku", ""), r.get("category", ""))
                            if kind and path:
                                entry["template_found"] = True
                                entry["template_source"] = kind
                                entry["template_name"] = path.name
                                entry["template_summary"] = inspect_template_summary(tpl, qty)
                            else:
                                if not cat_ok:
                                    cat_unreachable = True
                                entry["template_found"] = False
                                entry["template_source"] = None
                                entry["template_name"] = None
                                entry["template_summary"] = None
                            fb_enriched.append(entry)
                    fb_with_tpl = [e for e in fb_enriched if e.get("template_found") is True]
                    tpl_keys = {(e.get("template_source"), e.get("template_name")) for e in fb_with_tpl}
                    extra_fb: dict[str, Any] = {}
                    if not tech_ok or cat_unreachable:
                        fb_status = "share_unreachable"
                        fb_items = fb_enriched
                    elif not fb_with_tpl:
                        fb_status = "missing_template"
                        fb_items = fb_enriched
                    elif len(fb_with_tpl) != len(fb_enriched) or len(tpl_keys) != 1:
                        fb_status = "ambiguous_item_record"
                        fb_items = fb_enriched
                    else:
                        only_source, _only_name = next(iter(tpl_keys))
                        name_specs = {
                            (_norm_supplier_text(e.get("item_name")), _norm_supplier_text(e.get("spec")))
                            for e in fb_with_tpl
                        }
                        if only_source == "category" and len(name_specs) != 1:
                            fb_status = "ambiguous_item_record"
                            fb_items = fb_with_tpl
                        else:
                            chosen = dict(fb_with_tpl[0])
                            chosen["original_item_supplier"] = _norm_supplier_text(chosen.get("supplier"))
                            chosen["original_item_supplier_code"] = _norm_supplier_text(chosen.get("supplier_code"))
                            chosen["supplier"] = qms_names[0]
                            chosen["supplier_code"] = qms_code
                            chosen["supplier_source"] = "erp_supplier_cross_sku"
                            fb_status = "resolved_sku_fallback"
                            fb_items = [chosen]
                            extra_fb = {
                                "supplier_fallback_used": True,
                                "resolved_qms_supplier": qms_names[0],
                            }
                    payload_fb: dict[str, Any] = {
                        "ok": True,
                        "resolution_status": fb_status,
                        "erp_supplier_code": erp_sup_code,
                        "qms_supplier_code": qms_code,
                        "qms_supplier_names": qms_names,
                        "map_used": map_used,
                        "shares_reachable": {"tech": tech_ok, "category": cat_ok},
                        "query_sku": sku,
                        "query_qty": qty,
                        "count": len(fb_items),
                        "items": fb_items,
                    }
                    payload_fb.update(extra_fb)
                    print(json.dumps(payload_fb, ensure_ascii=False, indent=2))
                    return 0

            print(json.dumps({
                "ok": True,
                "resolution_status": "missing_item_record",
                "erp_supplier_code": erp_sup_code,
                "qms_supplier_code": qms_code,
                "qms_supplier_names": qms_names,
                "map_used": map_used,
                "query_sku": sku,
                "query_qty": qty,
                "count": 0,
                "items": [],
            }, ensure_ascii=False, indent=2))
            return 0

        tech_ok, cat_ok = _probe_template_shares()
        enriched = []
        for r in rows:
            entry = dict(r)
            if unique_jp and not _norm_supplier_text(entry.get("supplier")):
                entry["supplier"] = qms_names[0]
            kind, path, tpl = (None, None, [])
            if tech_ok or cat_ok:
                kind, path, tpl = find_template(r.get("sku", ""), r.get("category", ""))
            if kind and path:
                entry["template_found"] = True
                entry["template_source"] = kind
                entry["template_name"] = path.name
                entry["template_summary"] = inspect_template_summary(tpl, qty)
            else:
                entry["template_found"] = False
                entry["template_source"] = None
                entry["template_name"] = None
                entry["template_summary"] = None
            enriched.append(entry)

        with_tpl = [e for e in enriched if e.get("template_found") is True]
        if not tech_ok and not cat_ok:
            res_status = "share_unreachable"
        elif not with_tpl:
            res_status = "missing_template"
        elif len(with_tpl) > 1:
            res_status = "ambiguous_item_record"
        else:
            res_status = "ok"

        print(json.dumps({
            "ok": True,
            "resolution_status": res_status,
            "erp_supplier_code": erp_sup_code,
            "qms_supplier_code": qms_code,
            "qms_supplier_names": qms_names,
            "map_used": map_used,
            "shares_reachable": {"tech": tech_ok, "category": cat_ok},
            "query_sku": sku,
            "query_qty": qty,
            "count": len(enriched),
            "items": enriched,
        }, ensure_ascii=False, indent=2))
        return 0

    sup_filter = ""
    if args.supplier:
        sup_filter = f" AND 供应商名称 LIKE N'%{sql_escape(args.supplier.strip())}%'"
    sql = (
        "SELECT TOP 20 供应商ID AS item_id, RTRIM(ISNULL(物料编码,N'')) AS sku, "
        "RTRIM(ISNULL(物料名称,N'')) AS item_name, RTRIM(ISNULL(型号规格,N'')) AS spec, "
        "RTRIM(ISNULL(供应商名称,N'')) AS supplier, RTRIM(ISNULL(分类,N'')) AS category, "
        "CAST(停用 AS int) AS disabled "
        f"FROM NUVOSQL.dbo.商品表 WHERE 停用 = 0 AND 物料编码 = N'{sql_escape(sku)}'{sup_filter} "
        "ORDER BY 供应商ID DESC"
    )
    rows = run_qms_readonly_sql(sql)
    if not rows:
        # Fallback: prefix/contains match if exact SKU returned 0
        sql2 = (
            "SELECT TOP 20 供应商ID AS item_id, RTRIM(ISNULL(物料编码,N'')) AS sku, "
            "RTRIM(ISNULL(物料名称,N'')) AS item_name, RTRIM(ISNULL(型号规格,N'')) AS spec, "
            "RTRIM(ISNULL(供应商名称,N'')) AS supplier, RTRIM(ISNULL(分类,N'')) AS category, "
            "CAST(停用 AS int) AS disabled "
            f"FROM NUVOSQL.dbo.商品表 WHERE 停用 = 0 AND 物料编码 LIKE N'%{sql_escape(sku)}%'{sup_filter} "
            "ORDER BY 供应商ID DESC"
        )
        rows = run_qms_readonly_sql(sql2)

    enriched = []
    for r in rows:
        kind, path, tpl = find_template(r.get("sku", ""), r.get("category", ""))
        entry = dict(r)
        if kind and path:
            summary = inspect_template_summary(tpl, qty)
            entry["template_found"] = True
            entry["template_source"] = kind
            entry["template_name"] = path.name
            entry["template_summary"] = summary
        else:
            entry["template_found"] = False
            entry["template_source"] = None
            entry["template_name"] = None
            entry["template_summary"] = None
        enriched.append(entry)

    print(json.dumps({
        "ok": True,
        "query_sku": sku,
        "query_qty": qty,
        "count": len(enriched),
        "items": enriched,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    # 1. Verify inspector allowlist (reload on demand so env/config updates take effect;
    #    fail closed whenever NUVO_QMS_IQC_PILOT_FILE or NUVO_QMS_ROOT is explicitly configured)
    has_explicit_env = bool(
        (os.environ.get("NUVO_QMS_IQC_PILOT_FILE") or "").strip()
        or (os.environ.get("NUVO_QMS_ROOT") or "").strip()
    )
    pilots = load_pilot_inspectors()
    if not pilots and not has_explicit_env:
        pilots = PILOT_INSPECTORS
    if not pilots:
        cfg = _pilot_config_path()
        print(json.dumps({
            "ok": False,
            "error": f"未找到 QMS 来料检验试点白名单配置（{cfg}），请配置 NUVO_QMS_IQC_PILOT_FILE 或放置 qms-iqc-pilot.json。",
        }, ensure_ascii=False))
        return 1
    ins = pilots.get(args.inspector_ding_id or "")
    if not ins:
        print(json.dumps({
            "ok": False,
            "error": "当前用户不在 QMS 来料检验录入试点名单内（仅开放汪燕玲、沈曙光个人私聊）。",
        }, ensure_ascii=False))
        return 1

    # 2. Validate numeric/business fields
    if not re.fullmatch(r"\d{1,10}", str(args.delivery_no).strip()):
        print(json.dumps({"ok": False, "error": f"送货单号必须为纯数字整数（当前: {args.delivery_no}）"}, ensure_ascii=False))
        return 1
    delivery_no = int(str(args.delivery_no).strip())
    if delivery_no <= 0 or delivery_no > 2147483647:
        print(json.dumps({"ok": False, "error": f"送货单号超出 SQL INT 范围: {delivery_no}"}, ensure_ascii=False))
        return 1

    if args.qty <= 0:
        print(json.dumps({"ok": False, "error": "来料数量必须大于 0"}, ensure_ascii=False))
        return 1

    if args.result not in ("合格", "不合格"):
        print(json.dumps({"ok": False, "error": "检验结果必须由检验员明确给出：仅允许 '合格' 或 '不合格'"}, ensure_ascii=False))
        return 1

    rohs = (args.rohs or "不测").strip()
    if rohs not in ("不测", "合格", "不合格", "免检"):
        print(json.dumps({"ok": False, "error": f"RoHS结论无效: {rohs}（允许：不测/合格/不合格/免检）"}, ensure_ascii=False))
        return 1

    defect_qty = float(args.defect_qty or 0)
    defect_desc = (args.defect_desc or "").strip()
    if args.result == "不合格":
        if defect_qty <= 0:
            print(json.dumps({"ok": False, "error": "判定「不合格」时必须填写缺陷数（defect_qty > 0）"}, ensure_ascii=False))
            return 1
        if not defect_desc:
            print(json.dumps({"ok": False, "error": "判定「不合格」时必须填写不合格内容描述（defect_desc）"}, ensure_ascii=False))
            return 1
    else:
        if defect_qty != 0:
            print(json.dumps({"ok": False, "error": "判定「合格」时缺陷数须为 0"}, ensure_ascii=False))
            return 1

    ship_date = (args.ship_date or datetime.date.today().strftime("%Y-%m-%d")).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ship_date):
        print(json.dumps({"ok": False, "error": f"送货日期格式须为 YYYY-MM-DD（当前: {ship_date}）"}, ensure_ascii=False))
        return 1

    po_no = (args.po_no or "0000").strip() or "0000"
    level = (args.level or "普通").strip()
    if level not in ("普通", "加严", "放宽"):
        print(json.dumps({"ok": False, "error": f"检验级别无效: {level}"}, ensure_ascii=False))
        return 1

    if args.commit and not (args.note or "").strip():
        print(json.dumps({"ok": False, "error": "正式提交（commit=true）必须提供非空 note（写明检验员核对确认依据）"}, ensure_ascii=False))
        return 1

    # 3. Lookup active 商品表 row
    sql = (
        "SELECT TOP 1 供应商ID AS item_id, RTRIM(ISNULL(物料编码,N'')) AS sku, "
        "RTRIM(ISNULL(物料名称,N'')) AS item_name, RTRIM(ISNULL(型号规格,N'')) AS spec, "
        f"{_norm_sql_code_expr('供应商编号')} AS supplier_code, "
        f"{_norm_sql_name_expr('供应商名称')} AS supplier, RTRIM(ISNULL(分类,N'')) AS category, "
        "LOWER(LTRIM(RTRIM(ISNULL(简拼,N'')))) AS jp, "
        "CAST(停用 AS int) AS disabled "
        f"FROM NUVOSQL.dbo.商品表 WHERE 供应商ID = {int(args.item_id)}"
    )
    rows = run_qms_readonly_sql(sql)
    if not rows:
        print(json.dumps({"ok": False, "error": f"商品表中未找到 供应商ID={args.item_id}，请先调用 lookup 确认物料档案"}, ensure_ascii=False))
        return 1
    item = rows[0]
    if int(item.get("disabled") or 0) != 0:
        print(json.dumps({"ok": False, "error": f"物料 {item.get('sku')} (供应商ID={args.item_id}) 已停用，禁止录入"}, ensure_ascii=False))
        return 1
    supplier_arg = _norm_supplier_text(getattr(args, "supplier", ""))
    allow_supplier_override = bool(getattr(args, "allow_supplier_override", False))
    supplier_override = ""
    item["supplier"] = _norm_supplier_text(item.get("supplier"))
    if allow_supplier_override:
        if not supplier_arg:
            print(json.dumps({
                "ok": False,
                "error": "启用 --allow-supplier-override 时必须提供非空 --supplier 精确供应商名称",
            }, ensure_ascii=False))
            return 1
        if len(supplier_arg) > 50:
            print(json.dumps({
                "ok": False,
                "error": "传入 supplier 超过检验单.供应商名最大长度 50",
            }, ensure_ascii=False))
            return 1
        exact_ov_sql = (
            f"SELECT DISTINCT {_norm_sql_name_expr('供应商名称')} AS name, "
            f"{_norm_sql_code_expr('供应商编号')} AS code, "
            "CAST(ISNULL(停用, 0) AS int) AS disabled "
            f"FROM NUVOSQL.dbo.供应商表 "
            f"WHERE {_norm_sql_name_expr('供应商名称')} = N'{sql_escape(supplier_arg)}'"
        )
        ov_rows = run_qms_readonly_sql(exact_ov_sql)
        if not ov_rows:
            print(json.dumps({
                "ok": False,
                "error": f"未在供应商表中找到精确匹配「{supplier_arg}」的供应商（--allow-supplier-override 禁止模糊匹配）",
            }, ensure_ascii=False))
            return 1
        active_ov = [r for r in ov_rows if int(r.get("disabled") or 0) == 0]
        if not active_ov:
            print(json.dumps({
                "ok": False,
                "error": f"供应商「{supplier_arg}」已停用，拒绝覆写",
            }, ensure_ascii=False))
            return 1
        ov_names = list(
            dict.fromkeys(_norm_supplier_text(r.get("name")) for r in active_ov if _norm_supplier_text(r.get("name")))
        )
        ov_codes = list(
            dict.fromkeys(_norm_supplier_text(r.get("code")) for r in active_ov if _norm_supplier_text(r.get("code")))
        )
        if len(ov_names) != 1 or len(ov_codes) > 1:
            print(json.dumps({
                "ok": False,
                "error": f"供应商表中存在多条不同编码或名称的精确匹配「{supplier_arg}」记录，拒绝覆写",
            }, ensure_ascii=False))
            return 1
        item["supplier"] = ov_names[0]
        supplier_override = ov_names[0]
    elif item["supplier"]:
        if not _supplier_matches_existing(
            supplier_arg,
            item["supplier"],
            _norm_supplier_text(item.get("supplier_code")),
            _norm_supplier_text(item.get("jp")),
        ):
            print(json.dumps({
                "ok": False,
                "error": (
                    f"物料 {item.get('sku')} (供应商ID={args.item_id}) 商品表已有供应商「{item['supplier']}」，"
                    f"与传入 supplier「{supplier_arg}」不一致，请核对 item_id"
                ),
            }, ensure_ascii=False))
            return 1
    else:
        resolved_jp = _resolve_unique_supplier_name_by_jp(str(item.get("jp") or ""))
        if resolved_jp:
            if not _supplier_matches_existing(
                supplier_arg,
                resolved_jp,
                _norm_supplier_text(item.get("supplier_code")),
                _norm_supplier_text(item.get("jp")),
            ):
                print(json.dumps({
                    "ok": False,
                    "error": (
                        f"物料 {item.get('sku')} (供应商ID={args.item_id}) 简拼已唯一解析为供应商「{resolved_jp}」，"
                        f"与传入 supplier「{supplier_arg}」不一致，请核对 item_id"
                    ),
                }, ensure_ascii=False))
                return 1
            item["supplier"] = resolved_jp
        elif supplier_arg:
            resolved_sup, candidates = _resolve_unique_supplier_name_by_query(supplier_arg)
            if not resolved_sup:
                if len(candidates) > 1:
                    preview = "、".join(candidates[:8])
                    trunc_note = "等（结果已截断）" if len(candidates) >= 10 else ""
                    err_msg = (
                        f"传入 supplier「{supplier_arg}」匹配到多个供应商（{preview}{trunc_note}），"
                        "请传入更精确的完整供应商名称或供应商编号"
                    )
                elif len(supplier_arg) < 2:
                    err_msg = (
                        f"未在供应商表中找到精确匹配「{supplier_arg}」的供应商（模糊关键词至少需 2 个字符），禁止录入"
                    )
                else:
                    err_msg = f"未在供应商表中找到匹配「{supplier_arg}」的供应商，禁止录入"
                print(json.dumps({"ok": False, "error": err_msg}, ensure_ascii=False))
                return 1
            item_sup_code = _norm_supplier_text(item.get("supplier_code"))
            if item_sup_code:
                code_rows = run_qms_readonly_sql(
                    f"SELECT DISTINCT {_norm_sql_code_expr('供应商编号')} AS code "
                    f"FROM NUVOSQL.dbo.供应商表 "
                    f"WHERE {_norm_sql_name_expr('供应商名称')} = N'{sql_escape(resolved_sup)}'"
                )
                matched_codes = {
                    _norm_supplier_text(r.get("code")).lower()
                    for r in code_rows
                    if _norm_supplier_text(r.get("code"))
                }
                if matched_codes and item_sup_code.lower() not in matched_codes:
                    print(json.dumps({
                        "ok": False,
                        "error": (
                            f"物料 {item.get('sku')} (供应商ID={args.item_id}) 商品表已有供应商编号「{item_sup_code}」，"
                            f"与传入 supplier「{resolved_sup}」不一致，请核对 item_id"
                        ),
                    }, ensure_ascii=False))
                    return 1
            item["supplier"] = resolved_sup
            supplier_override = resolved_sup
        else:
            print(json.dumps({
                "ok": False,
                "error": (
                    f"物料 {item.get('sku')} (供应商ID={args.item_id}) 供应商名称为空且无法通过简拼唯一解析，禁止录入"
                    "（可传 supplier 参数按供应商表唯一解析）"
                ),
            }, ensure_ascii=False))
            return 1

    # 4. Load real inspection template (HARD REQUIREMENT — never fabricate empty TXT)
    tpl_kind, tpl_path, tpl_lines = find_template(item["sku"], item["category"])
    if not tpl_kind or not tpl_path:
        print(json.dumps({
            "ok": False,
            "error": (
                f"该物料暂无检验模板（已检查物料模板 {label16_of(item['sku'])}.txt 及分类模板 {item['category'] or '<空>'}.txt），"
                "为保证审核人能正常打开检验单，系统已拒绝录入；请先在质量客户端维护该物料/分类的检验模板。"
            ),
        }, ensure_ascii=False))
        return 1

    item_overrides: dict[str, str] = {}
    if args.item_notes_json:
        try:
            raw_overrides = json.loads(args.item_notes_json)
            item_overrides = validate_item_overrides(raw_overrides)
        except (ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1

    tpl_summary = inspect_template_summary(tpl_lines, args.qty, item_overrides=item_overrides)
    lines_147, auto_sample = render_147_txt_lines(
        tpl_lines,
        level=level,
        delivery_no=delivery_no,
        po_no=po_no,
        seq_no_placeholder="PENDING_SEQ",
        item_name=item["item_name"],
        spec=item["spec"],
        supplier=item["supplier"],
        qty=args.qty,
        sku=item["sku"],
        inspector=ins["qms_name"],
        ship_date=ship_date,
        result=args.result,
        rohs_result=rohs,
        defect_desc=defect_desc,
        item_overrides=item_overrides,
        remark=(args.remark or ""),
    )
    if args.sample_qty is not None:
        sample_qty = float(args.sample_qty)
    else:
        sample_qty = float(auto_sample)
    try:
        validate_iqc_invariants(
            qty=int(args.qty),
            sample_qty=sample_qty,
            defect_qty=defect_qty,
            result=args.result,
            defect_desc=defect_desc,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1

    payload = {
        "item_id": int(args.item_id),
        "delivery_no": delivery_no,
        "ship_date": ship_date,
        "po_no": po_no,
        "qty": int(args.qty),
        "sample_qty": sample_qty,
        "defect_qty": defect_qty,
        "result": args.result,
        "rohs_result": rohs,
        "defect_desc": defect_desc,
        "remark": (args.remark or ""),
        "inspector": ins["qms_name"],
        "inspector_num": ins["inspector_num"],
        "level": level,
        "allow_dup": bool(args.allow_dup),
        "supplier_override": supplier_override,
        "allow_supplier_override": allow_supplier_override,
        "txt_lines": lines_147,
    }

    with tempfile.TemporaryDirectory(prefix="qms_iqc_") as td:
        in_p = Path(td) / "in.json"
        out_p = Path(td) / "out.json"
        in_p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        cmd = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(WRITE_EXEC_PS1),
            "-InputJson", str(in_p),
            "-OutJson", str(out_p),
        ]
        if args.txt_dir:
            cmd.extend(["-TxtDir", args.txt_dir])
        if args.commit:
            cmd.append("-Commit")
            cmd.extend(["-Note", args.note.strip()])
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=_winps_env(), timeout=30)
        if out_p.exists():
            res = json.loads(out_p.read_text(encoding="utf-8"))
        else:
            res = {
                "ok": False,
                "mode": "commit" if args.commit else "dry-run",
                "error": (proc.stderr or proc.stdout or f"qms_iqc_write_exec.ps1 exited {proc.returncode}").strip(),
            }
        res["template_source"] = tpl_kind
        res["template_name"] = tpl_path.name
        res["template_summary"] = tpl_summary
        res["item_notes_applied"] = item_overrides
        if args.result == "不合格" and not item_overrides:
            warnings = res.get("warnings")
            if not isinstance(warnings, list):
                warnings = []
            warnings.append(
                "本次判「不合格」但未通过 item_notes 同步修改任何检验子项格；"
                "请确认正文子项（template_summary.sections[].slots[].cells）是否仍保留默认 ok。"
            )
            res["warnings"] = warnings
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1


def cmd_rebuild_txt(args: argparse.Namespace) -> int:
    """重建已有来料检验单的 .txt（只改写检验单文件，不动数据库）。

    默认仅允许 审核=0 的记录；加 --allow-audited 才允许重写已审核记录（只改检验单文件，数据库数据与审核状态一律不动）。
    模板必须存在。原文件先备份为 <name>.bak-时间戳。
    用途：版式修正后回写历史误生成的检验单文件，使其在客户端能正常显示与打印。
    """
    keys = [k.strip() for k in (args.record_keys or "").split(",") if k.strip()]
    if not keys:
        print(json.dumps({"ok": False, "error": "必须提供 --record-keys（逗号分隔的检验记录编号）"}, ensure_ascii=False))
        return 2
    in_list = ",".join("'" + sql_escape(k) + "'" for k in keys)
    sql = (
        "SELECT RTRIM(ISNULL(检验记录,N'')) AS record_key, RTRIM(ISNULL(送货序号,N'')) AS seq_no, "
        "CAST(送货单号 AS varchar(50)) AS delivery_no, CONVERT(varchar(10),送货日期,120) AS ship_date, "
        "RTRIM(ISNULL(级别,N'')) AS level, CAST(数量 AS int) AS qty, RTRIM(ISNULL(物料编码,N'')) AS sku, "
        "RTRIM(ISNULL(CAST(型号规格 AS nvarchar(500)),N'')) AS spec, RTRIM(ISNULL(CAST(供应商名 AS nvarchar(200)),N'')) AS supplier, "
        "RTRIM(ISNULL(CAST(订单号 AS nvarchar(50)),N'')) AS po_no, RTRIM(ISNULL(CAST(物料名 AS nvarchar(200)),N'')) AS item_name, "
        "RTRIM(ISNULL(检验人员,N'')) AS inspector, RTRIM(ISNULL(检验结果,N'')) AS result, "
        "RTRIM(ISNULL(RoHS结论,N'')) AS rohs, RTRIM(ISNULL(CAST(不合格内容 AS nvarchar(2000)),N'')) AS defect_desc, CAST(审核 AS int) AS audit_flag, "
        "RTRIM(ISNULL(CAST(j.审核员 AS nvarchar(50)),N'')) AS auditor, CONVERT(varchar(10),j.审核日期,120) AS audit_date, "
        "RTRIM(ISNULL(s.分类, N'')) AS category "
        "FROM NUVOSQL.dbo.检验单 j "
        "OUTER APPLY (SELECT TOP 1 分类 FROM NUVOSQL.dbo.商品表 sp WHERE sp.物料编码 = j.物料编码 ORDER BY 停用 ASC, 供应商ID DESC) s "
        f"WHERE j.检验记录 IN ({in_list})"
    )
    rows = run_qms_readonly_sql(sql)
    got = {r.get("record_key"): r for r in rows}
    txt_dir = Path(args.txt_dir) if args.txt_dir else SAVE_TXT_DIR
    results = []
    for key in keys:
        r = got.get(key)
        if not r:
            results.append({"record_key": key, "ok": False, "error": "数据库中找不到该检验记录"})
            continue
        if int(r.get("audit_flag") or 0) != 0 and not getattr(args, "allow_audited", False):
            results.append({"record_key": key, "ok": False,
                            "error": "该记录已审核（审核=1），默认拒绝改写；确需只重建检验单文件时加 --allow-audited"})
            continue
        sku = (r.get("sku") or "").strip()
        tpl_kind, tpl_path, tpl_lines = find_template(sku, (r.get("category") or "").strip())
        if not tpl_kind or not tpl_path:
            results.append({"record_key": key, "ok": False, "error": f"物料 {sku} 无检验模板，无法重建"})
            continue
        lines, _ = render_147_txt_lines(
            tpl_lines,
            level=(r.get("level") or "普通").strip() or "普通",
            delivery_no=int(str(r.get("delivery_no") or "0").strip() or 0),
            po_no=(r.get("po_no") or "0000").strip(),
            seq_no_placeholder=(r.get("seq_no") or "").strip(),
            item_name=(r.get("item_name") or "").strip(),
            spec=(r.get("spec") or "").strip(),
            supplier=(r.get("supplier") or "").strip(),
            qty=int(r.get("qty") or 0),
            sku=sku,
            inspector=(r.get("inspector") or "").strip(),
            ship_date=(r.get("ship_date") or "").strip(),
            result=(r.get("result") or "合格").strip(),
            rohs_result=(r.get("rohs") or "不测").strip(),
            defect_desc=(r.get("defect_desc") or "").strip(),
            item_overrides=None,
            remark=(getattr(args, "remark", "") or ""),
            # 已审核的单据把客户端写的确认人/确认日期带回，避免重建后审核信息丢失
            confirm_name=(r.get("auditor") or "").strip(),
            confirm_date=(r.get("audit_date") or "").strip().replace("-", "/"),
        )
        target = txt_dir / (key + ".txt")
        try:
            raw_bytes = validate_155_txt_roundtrip(lines)
            ts = datetime.datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
            tmp = txt_dir / f"{key}.txt.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
            tmp.write_bytes(raw_bytes)
            if tmp.stat().st_size != len(raw_bytes):
                tmp.unlink(missing_ok=True)
                raise OSError(f"temp file size mismatch: {tmp.stat().st_size} != {len(raw_bytes)}")
            bak = None
            if target.exists():
                bak = txt_dir / (key + ".txt.bak-" + ts)
                shutil.copy2(target, bak)
            os.replace(tmp, target)
            size = target.stat().st_size
            audit = {
                "ts": datetime.datetime.now().astimezone().isoformat(),
                "mode": "rewrite-txt",
                "record_key": key,
                "txt_path": str(target),
                "txt_bytes": size,
                "backup": str(bak) if bak else "",
                "note": args.note or "版式修正：检验标准归位到第 8 行（去多余空行）",
            }
            log_path = Path(_qms_query.LOG_DIR) / "write-audit.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(audit, ensure_ascii=False) + "\n")
            results.append({
                "record_key": key,
                "ok": True,
                "sku": sku,
                "qty": r.get("qty"),
                "txt_bytes": size,
                "lines": len(lines),
                "std_line": lines[7],
                "qty_line": lines[8],
                "sku_line": lines[10],
                "backup": str(bak) if bak else "",
            })
        except Exception as exc:
            results.append({"record_key": key, "ok": False, "error": f"写文件失败: {exc}"})
    ok = all(x.get("ok") for x in results)
    print(json.dumps({"ok": ok, "count": len(results), "results": results}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Audited QMS IQC Draft Writer (审核=0)")
    sub = ap.add_subparsers(dest="action", required=True)

    p_lk = sub.add_parser("lookup", help="Lookup 商品表 & real QMS inspection template")
    p_lk.add_argument("--sku", required=True)
    p_lk.add_argument("--supplier", default="")
    p_lk.add_argument("--supplier-code", default="", help="ERP supplier code for strict primary-key lookup")
    p_lk.add_argument("--supplier-code-map", default="", help="Path to ERP->QMS supplier code mapping JSON")
    p_lk.add_argument("--allow-sku-fallback", action="store_true", help="Allow cross-supplier SKU template fallback when ERP supplier code resolves uniquely (internal SMT PDA use)")
    p_lk.add_argument("--qty", type=int, default=100)

    p_cr = sub.add_parser("create", help="DRY-RUN or COMMIT unaudited QMS IQC draft (审核=0)")
    p_cr.add_argument("--inspector-ding-id", required=True)
    p_cr.add_argument("--item-id", type=int, required=True)
    p_cr.add_argument("--delivery-no", required=True)
    p_cr.add_argument("--po-no", default="0000")
    p_cr.add_argument("--ship-date", default="")
    p_cr.add_argument("--qty", type=int, required=True)
    p_cr.add_argument("--sample-qty", type=float, default=None)
    p_cr.add_argument("--result", required=True, choices=["合格", "不合格"])
    p_cr.add_argument("--rohs", default="不测")
    p_cr.add_argument("--defect-qty", type=float, default=0)
    p_cr.add_argument("--defect-desc", default="")
    p_cr.add_argument("--level", default="普通")
    p_cr.add_argument("--item-notes-json", default="")
    p_cr.add_argument("--remark", default="", help="检验单底部备注栏文字（版本号/厂家生产周期等，写入第 136 行）")
    p_cr.add_argument("--allow-dup", action="store_true")
    p_cr.add_argument("--supplier", default="", help="商品表供应商为空时可选：按供应商表唯一解析的供应商名称/简称/编号")
    p_cr.add_argument("--allow-supplier-override", action="store_true", help="内部受控开关（仅限 SMT PDA 跨供应商模板复用）：允许以供应商表精确唯一名称覆写商品表原供应商名")
    p_cr.add_argument("--txt-dir", default="")
    p_cr.add_argument("--commit", action="store_true")
    p_cr.add_argument("--note", default="")

    p_rb = sub.add_parser("rebuild-txt", help="重建已有未审核检验单的 .txt（只改文件，不动数据库）")
    p_rb.add_argument("--record-keys", required=True, help="逗号分隔的检验记录编号（含物料编码后缀，即 .txt 文件名去掉后缀）")
    p_rb.add_argument("--txt-dir", default="")
    p_rb.add_argument("--allow-audited", action="store_true", help="允许重写已审核记录的检验单文件（数据库与审核状态不动）")
    p_rb.add_argument("--remark", default="", help="重建时写入备注栏（第 136 行）的文字，不传则保留模板原值")
    p_rb.add_argument("--note", default="")

    args = ap.parse_args()
    if args.action == "lookup":
        return cmd_lookup(args)
    if args.action == "create":
        return cmd_create(args)
    if args.action == "rebuild-txt":
        return cmd_rebuild_txt(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
