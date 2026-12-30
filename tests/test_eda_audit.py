"""Unit tests for pure-stdlib ``adapters.hardware.eda_audit``."""

from __future__ import annotations

import io
import json
import struct
import zipfile
from pathlib import Path
from typing import Any

import pytest

from adapters.hardware import eda_audit


def _dir_entry(
    name: str,
    obj_type: int,
    left: int,
    right: int,
    child: int,
    start: int,
    size: int,
) -> bytes:
    buf = bytearray(128)
    if name:
        enc = (name + "\x00").encode("utf-16le")
        buf[: len(enc)] = enc
        struct.pack_into("<H", buf, 64, len(enc))
    buf[66] = obj_type
    buf[67] = 1
    struct.pack_into("<III", buf, 68, left, right, child)
    struct.pack_into("<I", buf, 116, start)
    struct.pack_into("<Q", buf, 120, size)
    return bytes(buf)


def _build_ole2(streams: dict[str, bytes], *, use_ministream: bool = False) -> bytes:
    """Build a minimal valid MS-CFB v3 container (supports 1-level folders and MiniStream)."""
    sector_size = 512
    sec_chunks: list[bytes] = []
    fat: list[int] = []

    def _alloc_chain(payload: bytes) -> int:
        if not payload:
            return 0xFFFFFFFE
        start = len(sec_chunks)
        n_secs = (len(payload) + sector_size - 1) // sector_size
        for i in range(n_secs):
            chunk = payload[i * sector_size : (i + 1) * sector_size].ljust(sector_size, b"\x00")
            sec_chunks.append(chunk)
            fat.append(start + i + 1 if i + 1 < n_secs else 0xFFFFFFFE)
        return start

    mini_chunks: list[bytes] = []
    minifat: list[int] = []

    def _alloc_mini(payload: bytes) -> int:
        start = len(mini_chunks)
        n_secs = (len(payload) + 63) // 64
        for i in range(n_secs):
            chunk = payload[i * 64 : (i + 1) * 64].ljust(64, b"\x00")
            mini_chunks.append(chunk)
            minifat.append(start + i + 1 if i + 1 < n_secs else 0xFFFFFFFE)
        return start

    folders: dict[str, dict[str, bytes]] = {}
    top_items: list[tuple[str, str, bytes | dict[str, bytes]]] = []
    for full_name, data in sorted(streams.items()):
        if "/" in full_name:
            folder, leaf = full_name.split("/", 1)
            folders.setdefault(folder, {})[leaf] = data
        else:
            top_items.append((full_name, "stream", data))
    for folder, children in sorted(folders.items()):
        top_items.append((folder, "storage", children))

    entries: list[bytes] = [b""]
    top_indices: list[int] = []
    for name, kind, payload in top_items:
        if kind == "stream":
            assert isinstance(payload, bytes)
            if use_ministream and 0 < len(payload) < 4096:
                start = _alloc_mini(payload)
            else:
                start = _alloc_chain(payload)
            top_indices.append(len(entries))
            entries.append(_dir_entry(name, 2, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, start, len(payload)))
        else:
            assert isinstance(payload, dict)
            child_indices: list[int] = []
            folder_idx = len(entries)
            entries.append(b"")
            for leaf_name, leaf_data in sorted(payload.items()):
                start = _alloc_mini(leaf_data) if (use_ministream and 0 < len(leaf_data) < 4096) else _alloc_chain(leaf_data)
                child_indices.append(len(entries))
                entries.append(_dir_entry(leaf_name, 2, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, start, len(leaf_data)))
            for i in range(len(child_indices) - 1):
                eb = bytearray(entries[child_indices[i]])
                struct.pack_into("<I", eb, 72, child_indices[i + 1])
                entries[child_indices[i]] = bytes(eb)
            entries[folder_idx] = _dir_entry(name, 1, 0xFFFFFFFF, 0xFFFFFFFF, child_indices[0], 0, 0)
            top_indices.append(folder_idx)

    for i in range(len(top_indices) - 1):
        eb = bytearray(entries[top_indices[i]])
        struct.pack_into("<I", eb, 72, top_indices[i + 1])
        entries[top_indices[i]] = bytes(eb)

    ms_bytes = b"".join(mini_chunks)
    ms_start = _alloc_chain(ms_bytes) if ms_bytes else 0xFFFFFFFE
    minifat_start = 0xFFFFFFFE
    num_minifat = 0
    if minifat:
        mf_bytes = struct.pack(f"<{len(minifat)}I", *minifat)
        minifat_start = _alloc_chain(mf_bytes)
        num_minifat = (len(mf_bytes) + sector_size - 1) // sector_size

    entries[0] = _dir_entry("Root Entry", 5, 0xFFFFFFFF, 0xFFFFFFFF, top_indices[0], ms_start, len(ms_bytes))
    dir_start = _alloc_chain(b"".join(entries))

    # Build enough FAT sectors to cover all allocated sectors (supports >128 sectors).
    total_data_plus_dir = len(sec_chunks)
    num_fat = 1
    while total_data_plus_dir + num_fat > num_fat * 128:
        num_fat += 1
    fat_sids: list[int] = []
    for _ in range(num_fat):
        fat_sids.append(len(fat))
        fat.append(0xFFFFFFFD)
    while len(fat) < num_fat * 128:
        fat.append(0xFFFFFFFF)
    for i, _sid in enumerate(fat_sids):
        sec_chunks.append(struct.pack("<128I", *fat[i * 128 : (i + 1) * 128]))

    hdr = bytearray(512)
    hdr[:8] = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
    struct.pack_into("<HH", hdr, 0x18, 0x003E, 0x0003)
    struct.pack_into("<H", hdr, 0x1C, 0xFFFE)
    struct.pack_into("<HH", hdr, 0x1E, 9, 6)
    struct.pack_into("<I", hdr, 0x2C, num_fat)
    struct.pack_into("<I", hdr, 0x30, dir_start)
    struct.pack_into("<I", hdr, 0x38, 4096 if use_ministream else 0)
    struct.pack_into("<I", hdr, 0x3C, minifat_start)
    struct.pack_into("<I", hdr, 0x40, num_minifat)
    struct.pack_into("<I", hdr, 0x44, 0xFFFFFFFE)
    difat = fat_sids + [0xFFFFFFFF] * (109 - len(fat_sids))
    struct.pack_into("<109I", hdr, 0x4C, *difat)
    return bytes(hdr) + b"".join(sec_chunks)


def _altium_records(recs: list[str | bytes]) -> bytes:
    buf = bytearray()
    for item in recs:
        raw = (item + "\x00").encode("utf-8") if isinstance(item, str) else item + b"\x00"
        buf.extend(struct.pack("<I", len(raw)))
        buf.extend(raw)
    return bytes(buf)


def _build_synthetic_sch() -> bytes:
    recs: list[str | bytes] = [
        "|HEADER=Protel for Windows - Schematic Capture Binary File Version 5.0",
        "|RECORD=1|LIBREFERENCE=Resistor|COMPONENTDESCRIPTION=RES|CURRENTPARTID=1|PARTCOUNT=2",  # 0: R1
        "|RECORD=34|OWNERINDEX=0|TEXT=R1",
        "|RECORD=41|OWNERINDEX=0|NAME=Comment|TEXT=10K-1%",
        "|RECORD=34|OWNERINDEX=--1|TEXT=BAD",  # malformed OWNERINDEX must not crash
        "|RECORD=1|LIBREFERENCE=Resistor|COMPONENTDESCRIPTION=RES|CURRENTPARTID=1|PARTCOUNT=2",  # 4: *R2
        "|RECORD=34|OWNERINDEX=4|TEXT=*R2",
        "|RECORD=41|OWNERINDEX=4|NAME=Comment|TEXT=1K",
        "|RECORD=1|LIBREFERENCE=Resistor|COMPONENTDESCRIPTION=RES|CURRENTPARTID=1|PARTCOUNT=2",  # 7: R2
        "|RECORD=34|OWNERINDEX=7|TEXT=R2",
        "|RECORD=41|OWNERINDEX=7|NAME=Comment|TEXT=DNP",
        "|RECORD=1|LIBREFERENCE=Cap|COMPONENTDESCRIPTION=CAP|CURRENTPARTID=1|PARTCOUNT=2",  # 10: C1
        "|RECORD=34|OWNERINDEX=10|TEXT=C1",
        "|RECORD=41|OWNERINDEX=10|NAME=Comment|TEXT=.082",
        "|RECORD=1|LIBREFERENCE=Cap|COMPONENTDESCRIPTION=ELEC|CURRENTPARTID=1|PARTCOUNT=2",  # 13: C2
        "|RECORD=34|OWNERINDEX=13|TEXT=C2",
        b"|RECORD=41|OWNERINDEX=13|NAME=Comment|TEXT=4.7\xb5F",  # Windows-1252 micro byte
        "|RECORD=1|LIBREFERENCE=OpAmp|CURRENTPARTID=1|PARTCOUNT=3",  # 16: U1A
        "|RECORD=34|OWNERINDEX=16|TEXT=U1",
        "|RECORD=41|OWNERINDEX=16|NAME=Comment|TEXT=TL072",
        "|RECORD=1|LIBREFERENCE=OpAmp|CURRENTPARTID=2|PARTCOUNT=3",  # 19: U1B (same comment!)
        "|RECORD=34|OWNERINDEX=19|TEXT=U1",
        "|RECORD=41|OWNERINDEX=19|NAME=Comment|TEXT=TL072",
        "|RECORD=1|LIBREFERENCE=Res|CURRENTPARTID=1|PARTCOUNT=2",  # 22: R9 DNP
        "|RECORD=34|OWNERINDEX=22|TEXT=R9",
        "|RECORD=41|OWNERINDEX=22|NAME=Comment|TEXT=DNP",
        "|RECORD=1|LIBREFERENCE=Conn|CURRENTPARTID=1|PARTCOUNT=2",  # 25: J1
        "|RECORD=34|OWNERINDEX=25|TEXT=J1",
        "|RECORD=41|OWNERINDEX=25|NAME=Comment|TEXT=HEADER2|%UTF8%TEXT=接插件2",
        "|RECORD=25|TEXT=AUDIO_IN",
        "|RECORD=17|TEXT=GND",
    ]
    return _build_ole2({"FileHeader": _altium_records(recs)}, use_ministream=True)


def _build_synthetic_pcb() -> bytes:
    recs: list[str | bytes] = [
        "|SOURCEDESIGNATOR=R1|PATTERN=1210(R)",
        "|SOURCEDESIGNATOR=R2*|PATTERN=0805(R)",
        "|SOURCEDESIGNATOR=C1|PATTERN=0805(C)",
        "|SOURCEDESIGNATOR=C2|PATTERN=CAP-RAD",
        "|SOURCEDESIGNATOR=U1|PATTERN=SOIC-8",
        "|SOURCEDESIGNATOR=R9|PATTERN=0805(R)",
        "|SOURCEDESIGNATOR=J1|PATTERN=HDR2",
        "|SOURCEDESIGNATOR=J1|PATTERN=HDR2",  # duplicate on PCB
    ]
    return _build_ole2({"Components6/Data": _altium_records(recs)}, use_ministream=True)


def _biff_rec(rec_id: int, payload: bytes) -> bytes:
    return struct.pack("<HH", rec_id, len(payload)) + payload


def _build_synthetic_xls(rows: list[list[str | float]], *, split_sst: bool = False) -> bytes:
    bof_globals = _biff_rec(0x0809, struct.pack("<HHII", 0x0600, 0x0005, 0, 0) + b"\x00" * 4)
    strings: list[str] = []
    str_map: dict[str, int] = {}
    for row in rows:
        for cell in row:
            if isinstance(cell, str) and cell not in str_map:
                str_map[cell] = len(strings)
                strings.append(cell)

    sst_recs = b""
    if split_sst and strings:
        # Force first string split across CONTINUE boundary with fHighByte switch.
        s0 = strings[0]
        half = max(1, len(s0) // 2)
        p1 = struct.pack("<IIHB", len(strings), len(strings), len(s0), 0x00) + s0[:half].encode("latin1")
        cont_body = bytearray(b"\x01" + s0[half:].encode("utf-16le"))
        for s in strings[1:]:
            enc = s.encode("utf-16le")
            cont_body.extend(struct.pack("<HB", len(s), 0x01) + enc)
        sst_recs = _biff_rec(0x00FC, p1) + _biff_rec(0x003C, bytes(cont_body))
    else:
        sst_buf = bytearray(struct.pack("<II", len(strings), len(strings)))
        for s in strings:
            enc = s.encode("utf-16le")
            sst_buf.extend(struct.pack("<HB", len(s), 0x01) + enc)
        sst_recs = _biff_rec(0x00FC, bytes(sst_buf))

    placeholder_bs = _biff_rec(0x0085, struct.pack("<IHBB", 0, 0, 5, 0) + b"Sheet")
    eof_globals = _biff_rec(0x000A, b"")
    ws_bof_pos = len(bof_globals) + len(placeholder_bs) + len(sst_recs) + len(eof_globals)
    boundsheet = _biff_rec(0x0085, struct.pack("<IHBB", ws_bof_pos, 0, 5, 0) + b"Sheet")

    ws = bytearray(_biff_rec(0x0809, struct.pack("<HHII", 0x0600, 0x0010, 0, 0) + b"\x00" * 4))
    for r_idx, row in enumerate(rows):
        for c_idx, cell in enumerate(row):
            if isinstance(cell, str):
                ws.extend(_biff_rec(0x00FD, struct.pack("<HHHI", r_idx, c_idx, 0, str_map[cell])))
            elif isinstance(cell, float) and cell == 2.0:
                # Exercise RK (int << 2 | 0x02)
                ws.extend(_biff_rec(0x027E, struct.pack("<HHHI", r_idx, c_idx, 0, (2 << 2) | 0x02)))
            else:
                ws.extend(_biff_rec(0x0203, struct.pack("<HHHd", r_idx, c_idx, 0, float(cell))))
    ws.extend(_biff_rec(0x000A, b""))
    return _build_ole2({"Workbook": bof_globals + boundsheet + sst_recs + eof_globals + bytes(ws)})


def _build_synthetic_xlsx(rows: list[list[str | float]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>',
        ]
        for r_idx, row in enumerate(rows, 1):
            lines.append(f'<row r="{r_idx}">')
            for c_idx, val in enumerate(row):
                col = chr(ord("A") + c_idx)
                ref = f"{col}{r_idx}"
                if isinstance(val, (int, float)):
                    lines.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    lines.append(f'<c r="{ref}" t="inlineStr"><is><t>{val}</t></is></c>')
            lines.append("</row>")
        lines.append("</sheetData></worksheet>")
        zf.writestr("xl/worksheets/sheet1.xml", "".join(lines))
    return buf.getvalue()


def test_describe_and_fail_closed_caller(tmp_path: Path) -> None:
    desc = eda_audit.describe_tools()
    assert [t["name"] for t in desc["tools"]] == ["eda_inspect_altium", "eda_check_bom", "eda_inspect_apx"]
    f = tmp_path / "x.SchDoc"
    f.write_bytes(_build_synthetic_sch())
    denied = eda_audit.invoke_action(action="eda_inspect_altium", arguments={"sch_path": str(f)})
    assert denied["ok"] is False
    assert "CONFIG_ERROR" in denied["error"]
    outside = eda_audit.invoke_action(
        action="eda_inspect_altium",
        arguments={"sch_path": str(f)},
        caller={"lane_dir": str(tmp_path / "other_lane")},
    )
    assert outside["ok"] is False
    assert "outside allowed directories" in outside["error"]


def test_lane_dir_overrides_static_allowed_dirs_and_blocks_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    robot_inbox = tmp_path / "robot-inbox"
    lanes_root = tmp_path / "lanes"
    own_lane = lanes_root / "group" / "dws__own"
    sibling_lane = lanes_root / "group" / "dws__other"
    (own_lane / "inbox").mkdir(parents=True)
    (own_lane / "sessions").mkdir(parents=True)
    sibling_lane.mkdir(parents=True)
    robot_inbox.mkdir(parents=True)

    sch_bytes = _build_synthetic_sch()
    own_sch = own_lane / "inbox" / "own.SchDoc"
    sess_sch = own_lane / "sessions" / "sess.SchDoc"
    sib_sch = sibling_lane / "sib.SchDoc"
    raw_sch = robot_inbox / "raw.SchDoc"
    for p in (own_sch, sess_sch, sib_sch, raw_sch):
        p.write_bytes(sch_bytes)

    static_env = f"{robot_inbox};{lanes_root}"
    monkeypatch.setenv("PULSAR_EDA_ALLOWED_DIRS", static_env)
    caller = {"lane_dir": str(own_lane)}

    for bad in (raw_sch, sib_sch, sess_sch):
        res_bad = eda_audit.invoke_action(
            action="eda_inspect_altium",
            arguments={"sch_path": str(bad)},
            caller=caller,
        )
        assert res_bad["ok"] is False

    res_ok = eda_audit.invoke_action(
        action="eda_inspect_altium",
        arguments={"sch_path": str(own_sch)},
        caller=caller,
    )
    assert res_ok["ok"] is True

    # Owner (empty lane_dir) retains access to static PULSAR_EDA_ALLOWED_DIRS
    res_owner = eda_audit.invoke_action(
        action="eda_inspect_altium",
        arguments={"sch_path": str(raw_sch)},
        caller={},
    )
    assert res_owner["ok"] is True

    # Empty static env still fails closed even with caller.lane_dir
    monkeypatch.setenv("PULSAR_EDA_ALLOWED_DIRS", "  ")
    res_empty = eda_audit.invoke_action(
        action="eda_inspect_altium",
        arguments={"sch_path": str(own_sch)},
        caller=caller,
    )
    assert res_empty["ok"] is False
    assert "CONFIG_ERROR" in res_empty["error"]

    # Invalid / unsafe lane_dir fails closed
    monkeypatch.setenv("PULSAR_EDA_ALLOWED_DIRS", static_env)
    for bad_lane in ("relative/lane", "/", r"D:/a/../b", r"\\?\D:\lane", r"\\server\share\lane"):
        res_bad_lane = eda_audit.invoke_action(
            action="eda_inspect_altium",
            arguments={"sch_path": str(raw_sch)},
            caller={"lane_dir": bad_lane},
        )
        assert res_bad_lane["ok"] is False


def test_inspect_altium_ministream_utf8_win1252_dups_and_macos_junk(tmp_path: Path) -> None:
    zip_path = tmp_path / "board.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("__MACOSX/._junk.SchDoc", b"not ole2")
        zf.writestr("demo/main.SchDoc", _build_synthetic_sch())
        zf.writestr("demo/main.PcbDoc", _build_synthetic_pcb())

    res = eda_audit.invoke_action(
        action="eda_inspect_altium",
        arguments={"sch_path": str(zip_path)},
        caller={"lane_dir": str(tmp_path)},
    )
    assert res["ok"] is True
    assert res["unique_designator_count"] == 7
    assert res["pcb_designator_count"] == 7
    assert res["pcb_duplicate_designators"] == ["J1"]
    assert res["only_in_sch_vs_pcb"] == []
    assert [c["designator"] for c in res["designator_conflicts"]] == ["R2"]
    assert [m["designator"] for m in res["multi_part_components"]] == ["U1"]


def test_check_bom_xls_xlsx_range_qty_none_and_win1252(tmp_path: Path) -> None:
    zip_path = tmp_path / "board.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("main.SchDoc", _build_synthetic_sch())
        zf.writestr("main.PcbDoc", _build_synthetic_pcb())

    bom_rows: list[list[str | float]] = [
        ["物料编码", "物料名称", "型号规格", "数量", "装 入 位 置"],
        ["N1SR0600103AQ", "贴片电阻", "1206-1/4W-10KΩ±5%", 1, "R1"],
        ["N1SR0800102AQ", "贴片电阻", "0805-1/8W-1KΩ±5%", 1, "*R2"],
        ["N1SR0800102BQ", "贴片电阻", "0805-1/8W-1KΩ±1%", 0, "R2"],
        ["1SC0810821AQ", "贴片电容", "0805-50V-82n±10%", 2.0, "C1"],  # RK=2 vs 1 des
        ["1CD11F0475AQ", "电解电容", "CD110-50V-4.7UF±20%", "", "C2"],  # blank qty != 0!
        ["ASC123456", "运放", "TL072", 1, "U1"],  # must NOT trigger ERP code hint
    ]
    xls_path = tmp_path / "bom.xls"
    xls_path.write_bytes(_build_synthetic_xls(bom_rows))
    xlsx_path = tmp_path / "bom.xlsx"
    xlsx_path.write_bytes(_build_synthetic_xlsx(bom_rows))

    for bp in (xls_path, xlsx_path):
        res = eda_audit.invoke_action(
            action="eda_check_bom",
            arguments={"sch_path": str(zip_path), "bom_path": str(bp)},
            caller={"inbox_dir": str(tmp_path)},
        )
        assert res["ok"] is True
        assert res["rc_value_mismatches"] == []  # verifies Win1252 4.7µF decoded!
        assert [x["designator"] for x in res["rc_tolerance_mismatches"]] == ["R1"]
        assert [x["designator"] for x in res["pcb_bom_package_mismatches"]] == ["R1"]
        assert [x["item_no"] for x in res["bom_qty_mismatches"]] == ["1SC0810821AQ"]
        assert [x["item_no"] for x in res["bom_code_package_hints"]] == ["N1SR0600103AQ"]


def test_biff8_sst_continue_and_formula_shrfmla_string(tmp_path: Path) -> None:
    xls_rows: list[list[str | float]] = [["HeaderAA", "Val"], ["RowBB", 1.5]]
    p = tmp_path / "cont.xls"
    p.write_bytes(_build_synthetic_xls(xls_rows, split_sst=True))
    rows, _ = eda_audit._read_biff8_rows(p.read_bytes())
    assert rows[0][0] == "HeaderAA"
    assert rows[1][0] == "RowBB"

    # Build minimal FORMULA + SHRFMLA + STRING sequence
    bof_g = _biff_rec(0x0809, struct.pack("<HHII", 0x0600, 0x0005, 0, 0) + b"\x00" * 4)
    ph_bs = _biff_rec(0x0085, struct.pack("<IHBB", 0, 0, 5, 0) + b"Sheet")
    eof_g = _biff_rec(0x000A, b"")
    ws_off = len(bof_g) + len(ph_bs) + len(eof_g)
    bs = _biff_rec(0x0085, struct.pack("<IHBB", ws_off, 0, 5, 0) + b"Sheet")
    ws = (
        _biff_rec(0x0809, struct.pack("<HHII", 0x0600, 0x0010, 0, 0) + b"\x00" * 4)
        + _biff_rec(0x0006, struct.pack("<HHH", 0, 0, 0) + b"\x00\x00\x00\x00\x00\x00\xff\xff")
        + _biff_rec(0x04BC, b"\x00" * 4)
        + _biff_rec(0x0207, struct.pack("<HB", 2, 0x00) + b"OK")
        + _biff_rec(0x000A, b"")
    )
    rows2, meta = eda_audit._read_biff8_rows(_build_ole2({"Workbook": bof_g + bs + eof_g + ws}))
    assert meta["sheet_name"] == "Sheet"
    assert rows2 == [["OK"]]


def test_security_difat_amp_deep_tree_col_limit_and_xxe(tmp_path: Path) -> None:
    # 1. DIFAT amplification (many slots pointing to sector 0)
    hdr = bytearray(512)
    hdr[:8] = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
    struct.pack_into("<HHHH", hdr, 0x18, 0x3E, 3, 0xFFFE, 9)
    struct.pack_into("<H", hdr, 0x20, 6)
    struct.pack_into("<I", hdr, 0x2C, 2)  # claims 2 FAT sectors
    struct.pack_into("<I", hdr, 0x44, 0xFFFFFFFE)
    struct.pack_into("<109I", hdr, 0x4C, 0, 0, *([0xFFFFFFFF] * 107))
    blob = bytes(hdr) + b"\xfe\xff\xff\xff" * 128 + b"\x00" * 512
    try:
        eda_audit._Ole2Reader(blob)
        raise AssertionError("expected duplicate FAT sector rejection")
    except eda_audit.EdaAuditError:
        pass

    # 2. Iterative tree walk with 1,200 sibling entries (no RecursionError)
    many = {f"S{i:04d}": b"x" for i in range(1100)}
    ole = eda_audit._Ole2Reader(_build_ole2(many))
    assert ole.exists("S1099")

    # 3. XML DOCTYPE/ENTITY rejection
    bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "1">]><root>&a;</root>'
    try:
        eda_audit._safe_xml_fromstring(bomb)
        raise AssertionError("expected DOCTYPE rejection")
    except eda_audit.EdaAuditError:
        pass

    # 4. XLSX column cap & invalid sharedStrings index
    bad_xlsx = tmp_path / "bad.xlsx"
    with zipfile.ZipFile(bad_xlsx, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", '<worksheet><sheetData><row r="1"><c r="XFD1"><v>1</v></c></row></sheetData></worksheet>')
    res_col = eda_audit.invoke_action(
        action="eda_check_bom",
        arguments={"sch_path": str(bad_xlsx), "bom_path": str(bad_xlsx)},
        allow_unrestricted=True,
    )
    assert res_col["ok"] is False

    # 5. Path traversal
    evil = str(tmp_path / ".." / "secret.SchDoc")
    assert eda_audit.invoke_action(action="eda_inspect_altium", arguments={"sch_path": evil}, allow_unrestricted=True)["ok"] is False


def test_rc_parsers_and_two_col_range_bom(tmp_path: Path) -> None:
    assert eda_audit._parse_resistor_ohms("10 1%", False) == 10.0
    assert eda_audit._parse_resistor_ohms("0603-10K-1%", True) == 10000.0
    assert eda_audit._parse_resistor_ohms("10mΩ", True) == 0.01
    assert eda_audit._parse_resistor_ohms("4K7", False) == 4700.0
    assert eda_audit._parse_resistor_ohms("100R", True) == 100.0
    assert eda_audit._parse_capacitor_pf("0805-50V-1U5", True) == 1_500_000.0
    assert eda_audit._parse_capacitor_pf("C0G-0805-2P2-50V", True) == 2.2
    assert eda_audit._parse_capacitor_pf("100nF", True) == 100_000.0
    assert eda_audit._parse_capacitor_pf("104K", True) == 100_000.0
    assert eda_audit._parse_tolerance_pct("10K 0.25%") == 0.25
    assert eda_audit._designator_prefix("RN1") == "RN"
    assert eda_audit._designator_prefix("CN1") == "CN"

    # 2-col BOM with range designators
    bom = eda_audit._parse_bom_table([["位号", "规格"], ["R1-R3", "0805-10K-1%"]])
    assert bom["item_row_count"] == 1
    assert bom["unique_designator_count"] == 3


def test_apx_deep_limits_dedup_and_stdin_invoke(tmp_path: Path, monkeypatch: object) -> None:
    apx_path = tmp_path / "demo.approjx"
    blob = struct.pack("<iiidd", -3, 1, 2, 0.1, 0.2)
    deep_open = "<GraphLimits>" + "<W>" * 12
    deep_close = "</W>" * 12 + "</GraphLimits>"
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Project HwModel="APx515" Version="4849">'
        '<SignalPath IsBenchMode="false"><Name>TONE-1</Name>'
        f"{deep_open}<YUnit>dBV</YUnit><BlobHandle Name=\"dup-1\" />{deep_close}"
        '<BlobHandle Name="dup-1" />'
        "</SignalPath></Project>"
    )
    with zipfile.ZipFile(apx_path, "w") as zf:
        zf.writestr("project.xml", xml)
        zf.writestr("Datas/dup-1", blob)

    res = eda_audit.invoke_action(
        action="",
        tool="mcp__eda__eda_inspect_apx",
        arguments={"approjx_path": str(apx_path)},
        caller={"lane_dir": str(tmp_path)},
    )
    assert res["ok"] is True
    assert res["limit_blob_count"] == 1
    assert res["data_blob_count"] == 1
    assert res["blobs"][0]["size_bytes"] == len(blob)

    # Exercise stdin --invoke handler via main()
    import sys

    payload = json.dumps(
        {
            "tool": "mcp__eda__eda_inspect_apx",
            "arguments": {"approjx_path": str(apx_path)},
            "caller": {"lane_dir": str(tmp_path)},
        }
    )
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))  # type: ignore[attr-defined]
    monkeypatch.setattr(sys, "stdout", out)  # type: ignore[attr-defined]
    rc = eda_audit.main(["--invoke"])
    assert rc == 0
    assert json.loads(out.getvalue())["hw_model"] == "APx515"


def test_qty_zero_filtered_repeated_header_biff5_tsv_xlsx_rph_and_bad_stdin(
    tmp_path: Path, monkeypatch: object
) -> None:
    import sys

    # 1. Repeated header row skipped & qty=0 excluded from active duplicate conflicts
    bom = eda_audit._parse_bom_table(
        [
            ["物料编码", "数量", "装 入 位 置"],
            ["N1SR0800681BQ", 0, "R46"],
            ["N1SR0806340AQ", 1, "R46"],
            ["物料编码", "数量", "装 入 位 置"],  # repeated page header
            ["N1SR0806340BQ", 1.5, "R1, R2"],  # fractional qty mismatch (1.5 != 2)
        ]
    )
    assert bom["item_row_count"] == 3
    assert bom["unparsed_designator_tokens"] == []
    assert bom["bom_duplicate_designators"] == []
    assert len(bom["zero_qty_bom_rows"]) == 1
    assert bom["zero_qty_bom_rows"][0]["item_no"] == "N1SR0800681BQ"
    assert [m["item_no"] for m in bom["bom_qty_mismatches"]] == ["N1SR0806340BQ"]

    # 2. BIFF5 'Book' stream rejected explicitly
    biff5 = _build_ole2({"Book": b"\x00" * 16})
    try:
        eda_audit._read_biff8_rows(biff5)
        raise AssertionError("expected BIFF5 rejection")
    except eda_audit.EdaAuditError as exc:
        assert "BIFF5" in str(exc)

    # 3. UTF-16 TSV support
    tsv_path = tmp_path / "bom.tsv"
    tsv_path.write_bytes("位号\t规格\nR1\t0805-10K-1%\n".encode("utf-16"))
    tsv_rows, tsv_meta = eda_audit._load_bom_rows(tsv_path)
    assert tsv_meta["sheet_count"] == 1
    assert tsv_rows[1] == ["R1", "0805-10K-1%"]

    # 4. XLSX <rPh> skipped & sheet2 chosen before sheet10 (natural sort)
    xlsx_buf = io.BytesIO()
    with zipfile.ZipFile(xlsx_buf, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>电阻</t><rPh><t>DIANZU</t></rPh></si></sst>",
        )
        zf.writestr(
            "xl/worksheets/sheet10.xml",
            '<worksheet><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>WRONG</t></is></c></row></sheetData></worksheet>',
        )
        zf.writestr(
            "xl/worksheets/sheet2.xml",
            '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>',
        )
    xlsx_rows, _ = eda_audit._read_xlsx_rows(xlsx_buf.getvalue())
    assert xlsx_rows == [["电阻"]]

    # 5. MULRK decoding
    mulrk_payload = struct.pack("<HH", 0, 1) + struct.pack("<HI", 0, (10 << 2) | 0x02) + struct.pack("<HI", 0, (250 << 2) | 0x03) + struct.pack("<H", 2)
    cells: dict[tuple[int, int], object] = {}
    eda_audit._decode_biff8_cell(0x00BD, mulrk_payload, [], cells)
    assert cells == {(0, 1): 10, (0, 2): 2.5}

    # 6. Non-object JSON stdin handled cleanly without traceback
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO("[1, 2, 3]"))  # type: ignore[attr-defined]
    monkeypatch.setattr(sys, "stdout", out)  # type: ignore[attr-defined]
    assert eda_audit.main(["--invoke"]) == 0
    assert json.loads(out.getvalue())["code"] == "INVALID_PAYLOAD"


def test_validate_input_path_blocks_symlink_and_junction_before_resolve(tmp_path: Path) -> None:
    import os
    import types

    root = tmp_path / "allowed"
    root.mkdir()
    real_file = root / "board.SchDoc"
    real_file.write_bytes(_build_synthetic_sch())

    if hasattr(os, "symlink"):
        link_in_root = root / "alias.SchDoc"
        link_in_root.symlink_to(real_file)
        try:
            eda_audit._validate_input_path(str(link_in_root), [root.resolve()])
            raise AssertionError("expected symlink inside allowed root to be rejected before resolve")
        except eda_audit.EdaAuditError as exc:
            assert "access denied" in str(exc)

    # Simulated Windows junction reparse point on target path
    def _fake_junction(_p: Path) -> Any:
        return types.SimpleNamespace(
            st_mode=0o100644,
            st_file_attributes=0x0400,
            st_reparse_tag=0xA0000003,
        )

    try:
        eda_audit._validate_input_path(
            str(real_file),
            [root.resolve()],
            lstat_fn=_fake_junction,
            is_windows=True,
        )
        raise AssertionError("expected Windows junction reparse point to be rejected")
    except eda_audit.EdaAuditError as exc:
        assert "access denied" in str(exc)

    # Simulated OneDrive cloud placeholder reparse tag must remain allowed
    def _fake_onedrive(_p: Path) -> Any:
        return types.SimpleNamespace(
            st_mode=0o100644,
            st_file_attributes=0x0400,
            st_reparse_tag=0x9000001A,
        )

    ok_path = eda_audit._validate_input_path(
        str(real_file),
        [root.resolve()],
        lstat_fn=_fake_onedrive,
        is_windows=True,
    )
    assert ok_path == real_file.resolve()


def test_code_pkg_regex_configurable_via_env_and_param(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        ["物料编码", "物料名称", "型号规格", "数量", "位号"],
        ["ACME-RES-0603-10K", "贴片电阻", "1206-1/4W-10KΩ±5%", 1, "R1"],
    ]

    # Default NuVo pattern does not match ACME code
    bom_default = eda_audit._parse_bom_table(rows)
    assert bom_default["bom_code_package_hints"] == []

    # Env var configures full SMD package capture group
    monkeypatch.setenv("EDA_AUDIT_CODE_PKG_REGEX", r"ACME-RES-(0402|0603|0805|1206)-")
    bom_env = eda_audit._parse_bom_table(rows)
    assert [h["code_prefix_pkg"] for h in bom_env["bom_code_package_hints"]] == ["0603"]

    # Explicit parameter overrides env var
    bom_param = eda_audit._parse_bom_table(rows, code_pkg_regex=r"NO_MATCH_(0402)")
    assert bom_param["bom_code_package_hints"] == []

    # Invalid regex and missing capture group fail closed with CONFIG_ERROR
    for bad_pat in (r"[unclosed", r"ACME-RES-0603"):
        try:
            eda_audit._parse_bom_table(rows, code_pkg_regex=bad_pat)
            raise AssertionError(f"expected CONFIG_ERROR for {bad_pat!r}")
        except eda_audit.EdaAuditError as exc:
            assert "CONFIG_ERROR" in str(exc)
