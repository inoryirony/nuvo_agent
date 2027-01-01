"""Pure-stdlib ISO/IEC 18004 Byte-mode QR Code encoder (versions 1-8, EC level M).

Zero third-party dependencies. Supports SVG rendering and a minimal vector PDF 1.4
fallback when no headless Chromium/Chrome binary is available.
"""

from __future__ import annotations

import html
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .types import ValidationError


@dataclass(frozen=True)
class _VersionSpec:
    version: int
    size: int
    ec_per_block: int
    groups: tuple[tuple[int, int], ...]  # (block_count, data_codewords_per_block)
    align_centers: tuple[int, ...]

    @property
    def data_codewords(self) -> int:
        return sum(count * dc for count, dc in self.groups)

    @property
    def byte_capacity(self) -> int:
        # Byte-mode header = 4-bit mode + 8-bit length (versions 1-9).
        return self.data_codewords - 2


_VERSION_SPECS: tuple[_VersionSpec, ...] = (
    _VersionSpec(1, 21, 10, ((1, 16),), ()),
    _VersionSpec(2, 25, 16, ((1, 28),), (6, 18)),
    _VersionSpec(3, 29, 26, ((1, 44),), (6, 22)),
    _VersionSpec(4, 33, 18, ((2, 32),), (6, 26)),
    _VersionSpec(5, 37, 24, ((2, 43),), (6, 30)),
    _VersionSpec(6, 41, 16, ((4, 27),), (6, 34)),
    _VersionSpec(7, 45, 18, ((4, 31),), (6, 22, 38)),
    _VersionSpec(8, 49, 22, ((2, 38), (2, 39)), (6, 24, 42)),
)

_FORMAT_EC_M = 0b00
_FORMAT_MASK = 0x5412
_FORMAT_POLY = 0x537
_VERSION_POLY = 0x1F25


def _build_gf_tables() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    val = 1
    for i in range(255):
        exp[i] = val
        log[val] = i
        val <<= 1
        if val & 0x100:
            val ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _build_gf_tables()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_remainder(data: Sequence[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = rem[i]
        if factor == 0:
            continue
        for j in range(1, len(gen)):
            rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data) :]


def _select_spec(byte_len: int) -> _VersionSpec:
    for spec in _VERSION_SPECS:
        if byte_len <= spec.byte_capacity:
            return spec
    raise ValidationError(
        f"QR payload too long ({byte_len} bytes); max supported is {_VERSION_SPECS[-1].byte_capacity}"
    )


def _encode_data_codewords(raw: bytes, spec: _VersionSpec) -> list[int]:
    bits: list[int] = []

    def push(value: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((value >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(raw), 8)  # Character count (versions 1-9)
    for b in raw:
        push(b, 8)

    max_bits = spec.data_codewords * 8
    terminator = min(4, max_bits - len(bits))
    push(0, terminator)
    while len(bits) % 8 != 0:
        bits.append(0)

    out = [
        int("".join(str(bit) for bit in bits[i : i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(out) < spec.data_codewords:
        out.append(pad_bytes[pad_idx & 1])
        pad_idx += 1
    return out


def _interleave_with_ec(data_words: list[int], spec: _VersionSpec) -> list[int]:
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, length in spec.groups:
        for _ in range(count):
            chunk = data_words[offset : offset + length]
            offset += length
            blocks.append(chunk)
            ec_blocks.append(_rs_remainder(chunk, spec.ec_per_block))

    result: list[int] = []
    max_data = max(len(b) for b in blocks)
    for idx in range(max_data):
        for blk in blocks:
            if idx < len(blk):
                result.append(blk[idx])
    for idx in range(spec.ec_per_block):
        for ec in ec_blocks:
            result.append(ec[idx])
    return result


def _bch_format_bits(mask_id: int) -> int:
    data = (_FORMAT_EC_M << 3) | (mask_id & 0b111)
    val = data << 10
    for shift in range(14, 9, -1):
        if val & (1 << shift):
            val ^= _FORMAT_POLY << (shift - 10)
    return ((data << 10) | val) ^ _FORMAT_MASK


def _bch_version_bits(version: int) -> int:
    val = version << 12
    for shift in range(17, 11, -1):
        if val & (1 << shift):
            val ^= _VERSION_POLY << (shift - 12)
    return (version << 12) | val


def _init_function_grid(spec: _VersionSpec) -> tuple[list[list[int]], list[list[bool]]]:
    n = spec.size
    grid = [[0] * n for _ in range(n)]
    reserved = [[False] * n for _ in range(n)]

    def mark(r: int, c: int, dark: int) -> None:
        if 0 <= r < n and 0 <= c < n:
            grid[r][c] = dark
            reserved[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                inside = 0 <= dr <= 6 and 0 <= dc <= 6
                if not inside:
                    mark(top + dr, left + dc, 0)
                    continue
                border = dr in (0, 6) or dc in (0, 6)
                center = 2 <= dr <= 4 and 2 <= dc <= 4
                mark(top + dr, left + dc, 1 if (border or center) else 0)

    place_finder(0, 0)
    place_finder(0, n - 7)
    place_finder(n - 7, 0)

    for i in range(8, n - 8):
        bit = 1 if (i % 2 == 0) else 0
        mark(6, i, bit)
        mark(i, 6, bit)

    _place_alignment_patterns(spec, mark)
    _reserve_format_and_version(spec, mark)
    mark(4 * spec.version + 9, 8, 1)  # Mandatory dark module
    return grid, reserved


def _place_alignment_patterns(
    spec: _VersionSpec, mark: Callable[[int, int, int], None]
) -> None:
    if not spec.align_centers:
        return
    last = spec.align_centers[-1]
    for cy in spec.align_centers:
        for cx in spec.align_centers:
            if (cy == 6 and cx == 6) or (cy == 6 and cx == last) or (cy == last and cx == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = 1 if max(abs(dr), abs(dc)) in (0, 2) else 0
                    mark(cy + dr, cx + dc, dark)


def _reserve_format_and_version(
    spec: _VersionSpec, mark: Callable[[int, int, int], None]
) -> None:
    n = spec.size
    for i in range(9):
        if i != 6:
            mark(8, i, 0)
            mark(i, 8, 0)
    for i in range(8):
        mark(8, n - 1 - i, 0)
        mark(n - 1 - i, 8, 0)
    if spec.version >= 7:
        for i in range(6):
            for j in range(3):
                mark(n - 11 + j, i, 0)
                mark(i, n - 11 + j, 0)


def _place_data_bits(
    grid: list[list[int]], reserved: list[list[bool]], codewords: list[int]
) -> None:
    n = len(grid)
    bits: list[int] = []
    for word in codewords:
        for shift in range(7, -1, -1):
            bits.append((word >> shift) & 1)

    bit_idx = 0
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if upward else range(n)
        for r in rows:
            for c in (col, col - 1):
                if not reserved[r][c]:
                    grid[r][c] = bits[bit_idx] if bit_idx < len(bits) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2


def _mask_bit(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _apply_format_and_version(grid: list[list[int]], spec: _VersionSpec, mask_id: int) -> None:
    n = spec.size
    fmt = _bch_format_bits(mask_id)
    for i in range(15):
        bit = (fmt >> i) & 1
        # Copy 1 around top-left finder
        if i < 6:
            grid[i][8] = bit
        elif i < 8:
            grid[i + 1][8] = bit
        elif i == 8:
            grid[8][7] = bit
        else:
            grid[8][14 - i] = bit
        # Copy 2 across bottom-left and top-right finders
        if i < 8:
            grid[8][n - 1 - i] = bit
        else:
            grid[n - 15 + i][8] = bit

    if spec.version >= 7:
        vbits = _bch_version_bits(spec.version)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = n - 11 + (i % 3)
            grid[r][c] = bit
            grid[c][r] = bit


def _line_run_penalty(line: Sequence[int]) -> int:
    penalty = 0
    run_val = line[0]
    run_len = 1
    for cell in line[1:]:
        if cell == run_val:
            run_len += 1
        else:
            if run_len >= 5:
                penalty += 3 + (run_len - 5)
            run_val = cell
            run_len = 1
    if run_len >= 5:
        penalty += 3 + (run_len - 5)
    return penalty


def _finder_pattern_penalty(line: Sequence[int]) -> int:
    pat_a = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pat_b = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    hits = 0
    tup = tuple(line)
    for i in range(len(tup) - 10):
        seg = tup[i : i + 11]
        if seg in (pat_a, pat_b):
            hits += 40
    return hits


def _penalty_score(grid: list[list[int]]) -> int:
    n = len(grid)
    score = 0
    for r in range(n):
        row = grid[r]
        score += _line_run_penalty(row) + _finder_pattern_penalty(row)
    for c in range(n):
        col = [grid[r][c] for r in range(n)]
        score += _line_run_penalty(col) + _finder_pattern_penalty(col)

    for r in range(n - 1):
        for c in range(n - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3

    dark = sum(sum(row) for row in grid)
    pct = (dark * 100) / (n * n)
    score += int(abs(pct - 50) // 5) * 10
    return score


def encode_qr_matrix(payload: str) -> tuple[tuple[bool, ...], ...]:
    """Encode UTF-8 text into a scannable ISO/IEC 18004 QR Code matrix (EC level M)."""
    raw = payload.encode("utf-8")
    if not raw:
        raise ValidationError("QR payload must be non-empty")
    spec = _select_spec(len(raw))
    data_words = _encode_data_codewords(raw, spec)
    full_words = _interleave_with_ec(data_words, spec)
    base_grid, reserved = _init_function_grid(spec)
    _place_data_bits(base_grid, reserved, full_words)

    best_score = -1
    best_grid: list[list[int]] = base_grid
    for mask_id in range(8):
        candidate = [row[:] for row in base_grid]
        for r in range(spec.size):
            for c in range(spec.size):
                if not reserved[r][c] and _mask_bit(mask_id, r, c):
                    candidate[r][c] ^= 1
        _apply_format_and_version(candidate, spec, mask_id)
        score = _penalty_score(candidate)
        if best_score < 0 or score < best_score:
            best_score = score
            best_grid = candidate

    return tuple(tuple(bool(cell) for cell in row) for row in best_grid)


def render_qr_svg(
    payload: str,
    *,
    module_px: int = 4,
    quiet_modules: int = 4,
    label: str = "SRM delivery QR code",
) -> str:
    """Render payload as a crisp single-path SVG QR Code with quiet zone."""
    if module_px < 1 or quiet_modules < 4:
        raise ValidationError("module_px must be >= 1 and quiet_modules must be >= 4")
    matrix = encode_qr_matrix(payload)
    n = len(matrix)
    dim = (n + quiet_modules * 2) * module_px
    parts: list[str] = []
    for r, row in enumerate(matrix):
        y = (r + quiet_modules) * module_px
        for c, dark in enumerate(row):
            if dark:
                x = (c + quiet_modules) * module_px
                parts.append(f"M{x},{y}h{module_px}v{module_px}h-{module_px}z")
    d = "".join(parts)
    esc_label = html.escape(label, quote=True)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" role="img" aria-label="{esc_label}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path d="{d}" fill="#141312"/>'
        f"</svg>"
    )


def _pdf_escape(text: str) -> str:
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    safe = cleaned.encode("ascii", errors="replace").decode("ascii")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def render_qr_minimal_pdf(
    payload: str,
    *,
    title: str,
    lines: Sequence[str],
) -> bytes:
    """Pure-Python valid PDF 1.4 fallback with vector QR modules (ASCII header lines)."""
    matrix = encode_qr_matrix(payload)
    n = len(matrix)
    page_w, page_h = 595, 842
    module_pt = min(4.0, 220.0 / (n + 8))
    quiet = 4
    qr_w = (n + quiet * 2) * module_pt
    origin_x = (page_w - qr_w) / 2.0
    origin_y = page_h - 140.0 - qr_w

    cmds: list[str] = [
        "1 1 1 rg",
        f"{origin_x:.2f} {origin_y:.2f} {qr_w:.2f} {qr_w:.2f} re f",
        "0 0 0 rg",
        "BT /F1 18 Tf 54 780 Td",
        f"({_pdf_escape(title)}) Tj ET",
    ]
    visible_lines = list(lines[:12])
    if len(lines) > 12:
        visible_lines.append(f"... (+{len(lines) - 12} more lines omitted)")
    y_cursor = 748
    for line in visible_lines:
        cmds.append(f"BT /F1 10 Tf 54 {y_cursor} Td ({_pdf_escape(line)}) Tj ET")
        y_cursor -= 15

    for r, row in enumerate(matrix):
        ry = origin_y + (n + quiet - 1 - r) * module_pt
        for c, dark in enumerate(row):
            if dark:
                rx = origin_x + (c + quiet) * module_pt
                cmds.append(f"{rx:.2f} {ry:.2f} {module_pt:.2f} {module_pt:.2f} re f")

    token_label = f"QR Token: {payload}"
    tok_y = origin_y - 22.0
    for idx in range(0, len(token_label), 78):
        chunk = token_label[idx : idx + 78]
        cmds.append(f"BT /F1 9 Tf 54 {tok_y:.2f} Td ({_pdf_escape(chunk)}) Tj ET")
        tok_y -= 12.0
    stream_bytes = "\n".join(cmds).encode("ascii")

    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        (
            f"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w} {page_h}] "
            "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n"
        ).encode("ascii"),
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        (
            f"5 0 obj << /Length {len(stream_bytes)} >> stream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream endobj\n"
        ),
    ]

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (
            f"trailer << /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


__all__ = [
    "encode_qr_matrix",
    "render_qr_minimal_pdf",
    "render_qr_svg",
]
