"""Deterministic fail-closed validators for QMS fixed-template and inspection writers.

Designed to prevent three real production failure classes before any file or DB commit:
1. Positional text corruption (wrong line count, embedded CR/LF/control separators shifting
   subsequent lines, missing trailing CRLF, or encoding corruption breaking QMS parsers).
2. Contradictory inspection records (e.g. result='不合格' with fail_qty=0, pass+fail != sample,
   result='合格' with unexplained defects, or silently defaulting disposition like '回用').
3. Corrupt/empty/wrong-format attachments referenced by DB rows so QMS clients never choke
   opening an unopenable sheet.
"""

from __future__ import annotations

import os
import zipfile
import zlib
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
OLE2_MIN_BYTES = 512
ZIP_MAGIC = b"PK\x03\x04"
MAX_TEXT_ATTACHMENT_BYTES = 20 * 1024 * 1024

_OLE2_EXTS = frozenset({".xls", ".doc", ".ppt"})
_ZIP_EXTS = frozenset({".xlsx", ".docx", ".xlsm", ".pptx"})
_OOXML_EXTS = frozenset({".xlsx", ".docx", ".xlsm", ".pptx"})
_TEXT_EXTS = frozenset({".txt", ".csv", ".tsv"})

_PASS_RESULTS = frozenset({"合格", "OK", "PASS", "ACCEPT", "ACCEPTED"})
_FAIL_RESULTS = frozenset({"不合格", "批退", "NG", "FAIL", "REJECT", "REJECTED"})

# Every line-break character recognized by Python str.splitlines() plus NUL.
_FORBIDDEN_INLINE_LINEBREAKS = (
    "\r",
    "\n",
    "\x00",
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x85",
    "\u2028",
    "\u2029",
)
_FORBIDDEN_CONTROL_LINEBREAKS = ("\x00", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")


class TemplateValidationError(ValueError):
    """Structured fail-closed validation error carrying a machine-readable code."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}


def _require_non_neg_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TemplateValidationError(
            "INVALID_INSPECTION_QTY",
            f"{name} must be a non-negative integer, got {value!r}.",
            details={"field": name, "value": value},
        )
    return value


def _classify_result(result: str) -> str:
    raw = str(result or "").strip()
    if not raw:
        raise TemplateValidationError(
            "INVALID_INSPECTION_RESULT",
            "Inspection result must be non-empty.",
            details={"result": result},
        )
    upper = raw.upper()
    if raw in _PASS_RESULTS or upper in _PASS_RESULTS:
        return "pass"
    if raw in _FAIL_RESULTS or upper in _FAIL_RESULTS:
        return "fail"
    raise TemplateValidationError(
        "INVALID_INSPECTION_RESULT",
        f"Unrecognized inspection result {raw!r}.",
        details={"result": raw},
    )


def validate_inspection_invariants(
    *,
    result: str,
    sample_qty: int | None = None,
    pass_qty: int | None = None,
    fail_qty: int | None = None,
    disposition: str | None = None,
    require_disposition_on_fail: bool = False,
    explicit_disposition: bool = True,
    fail_count_tracked: bool = True,
    allow_fail_on_pass_note: str | None = None,
    allow_pass_plus_fail_le_sample: bool = False,
    extra_defect_counts: Sequence[int] = (),
) -> None:
    """Enforce deterministic count, result, and disposition invariants before write/commit."""
    verdict = _classify_result(result)

    s_qty = _require_non_neg_int("sample_qty", sample_qty) if sample_qty is not None else None
    p_qty = _require_non_neg_int("pass_qty", pass_qty) if pass_qty is not None else None
    f_qty = _require_non_neg_int("fail_qty", fail_qty) if fail_qty is not None else None
    extra_vals = [_require_non_neg_int(f"extra_defect_counts[{i}]", v) for i, v in enumerate(extra_defect_counts)]

    if s_qty is not None:
        if p_qty is not None and p_qty > s_qty:
            raise TemplateValidationError(
                "INSPECTION_QTY_INVARIANT",
                f"pass_qty ({p_qty}) cannot exceed sample_qty ({s_qty}).",
                details={"sample_qty": s_qty, "pass_qty": p_qty, "fail_qty": f_qty},
            )
        if f_qty is not None and f_qty > s_qty:
            raise TemplateValidationError(
                "INSPECTION_QTY_INVARIANT",
                f"fail_qty ({f_qty}) cannot exceed sample_qty ({s_qty}).",
                details={"sample_qty": s_qty, "pass_qty": p_qty, "fail_qty": f_qty},
            )
        if p_qty is not None and f_qty is not None:
            total = p_qty + f_qty
            if allow_pass_plus_fail_le_sample:
                if total > s_qty:
                    raise TemplateValidationError(
                        "INSPECTION_QTY_INVARIANT",
                        f"pass_qty ({p_qty}) + fail_qty ({f_qty}) = {total} exceeds sample_qty ({s_qty}).",
                        details={"sample_qty": s_qty, "pass_qty": p_qty, "fail_qty": f_qty},
                    )
            elif total != s_qty:
                raise TemplateValidationError(
                    "INSPECTION_QTY_INVARIANT",
                    f"pass_qty ({p_qty}) + fail_qty ({f_qty}) = {total} != sample_qty ({s_qty}).",
                    details={"sample_qty": s_qty, "pass_qty": p_qty, "fail_qty": f_qty},
                )

    disp_clean = str(disposition or "").strip()
    has_defect_tracking = f_qty is not None or bool(extra_vals)
    tracked_total = (f_qty or 0) + sum(extra_vals)

    if verdict == "fail":
        if fail_count_tracked and has_defect_tracking and tracked_total == 0:
            raise TemplateValidationError(
                "CONTRADICTORY_INSPECTION_RESULT",
                f"Result is {result!r} but fail/defect count is 0; refusing contradictory inspection record.",
                details={
                    "result": result,
                    "sample_qty": s_qty,
                    "pass_qty": p_qty,
                    "fail_qty": f_qty,
                    "extra_defect_counts": extra_vals,
                },
            )
        if not explicit_disposition and disp_clean:
            raise TemplateValidationError(
                "SILENT_DISPOSITION_DEFAULT",
                f"Disposition {disp_clean!r} cannot be silently defaulted on {result!r}; require explicit operator choice.",
                details={"result": result, "disposition": disp_clean},
            )
        if require_disposition_on_fail and (not disp_clean or not explicit_disposition):
            raise TemplateValidationError(
                "MISSING_DISPOSITION",
                f"Explicit non-empty disposition is required when result is {result!r}.",
                details={"result": result, "disposition": disp_clean, "explicit_disposition": explicit_disposition},
            )
    else:
        if has_defect_tracking and tracked_total > 0:
            note_clean = str(allow_fail_on_pass_note or "").strip()
            if not note_clean:
                raise TemplateValidationError(
                    "CONTRADICTORY_INSPECTION_RESULT",
                    f"Result is {result!r} with defects={tracked_total} > 0 without an explicit override note (e.g. AQL Ac>=1).",
                    details={
                        "result": result,
                        "sample_qty": s_qty,
                        "pass_qty": p_qty,
                        "fail_qty": f_qty,
                        "extra_defect_counts": extra_vals,
                    },
                )


def validate_positional_text_roundtrip(
    rendered_text: str | bytes,
    *,
    expected_lines: int,
    expected_fields: Mapping[int, str],
    line_ending: str = "\r\n",
    forbid_embedded_newlines: bool = True,
    require_trailing_newline: bool = True,
    encoding: str | None = None,
    source_lines: Sequence[str] | None = None,
) -> list[str]:
    """Validate fixed-line positional text: line count, no stray breaks, encoding round-trip, and 1-based fields."""
    if not isinstance(rendered_text, (str, bytes)):
        raise TemplateValidationError(
            "INVALID_RENDERED_TEXT_TYPE",
            f"rendered_text must be str or bytes, got {type(rendered_text).__name__}.",
            details={"type": type(rendered_text).__name__},
        )
    if isinstance(expected_lines, bool) or not isinstance(expected_lines, int) or expected_lines <= 0:
        raise TemplateValidationError(
            "INVALID_EXPECTED_LINES",
            f"expected_lines must be a positive integer, got {expected_lines!r}.",
            details={"expected_lines": expected_lines},
        )
    if line_ending not in ("\r\n", "\n"):
        raise TemplateValidationError(
            "INVALID_LINE_ENDING",
            f"Unsupported line_ending {line_ending!r}; expected '\\r\\n' or '\\n'.",
            details={"line_ending": line_ending},
        )

    if source_lines is not None:
        if len(source_lines) != expected_lines:
            raise TemplateValidationError(
                "POSITIONAL_LINE_COUNT_MISMATCH",
                f"source_lines length mismatch: got {len(source_lines)}, expected {expected_lines}.",
                details={"actual_lines": len(source_lines), "expected_lines": expected_lines},
            )
        if forbid_embedded_newlines:
            for idx, val in enumerate(source_lines, start=1):
                if not isinstance(val, str):
                    raise TemplateValidationError(
                        "POSITIONAL_LINE_TYPE_ERROR",
                        f"Line {idx} must be str, got {type(val).__name__}.",
                        details={"line": idx},
                    )
                for ch in _FORBIDDEN_INLINE_LINEBREAKS:
                    if ch in val:
                        raise TemplateValidationError(
                            "EMBEDDED_NEWLINE_FORBIDDEN",
                            f"Line {idx} contains forbidden embedded line-break/control character {ch!r}, which would shift positional layout.",
                            details={"line": idx, "char": repr(ch)},
                        )

    if isinstance(rendered_text, bytes):
        codec = encoding or "utf-8"
        try:
            text = rendered_text.decode(codec, errors="strict")
        except LookupError as exc:
            raise TemplateValidationError(
                "INVALID_ENCODING",
                f"Unknown text encoding {codec!r}: {exc}",
                details={"encoding": codec},
            ) from exc
        except UnicodeDecodeError as exc:
            raise TemplateValidationError(
                "POSITIONAL_ENCODING_ERROR",
                f"Rendered positional bytes failed strict {codec} decode: {exc}",
                details={"encoding": codec},
            ) from exc
    else:
        text = rendered_text
        if encoding:
            try:
                encoded = text.encode(encoding, errors="strict")
                decoded = encoded.decode(encoding, errors="strict")
            except LookupError as exc:
                raise TemplateValidationError(
                    "INVALID_ENCODING",
                    f"Unknown text encoding {encoding!r}: {exc}",
                    details={"encoding": encoding},
                ) from exc
            except (UnicodeEncodeError, UnicodeDecodeError) as exc:
                raise TemplateValidationError(
                    "POSITIONAL_ENCODING_ERROR",
                    f"Rendered positional text failed strict {encoding} round-trip: {exc}",
                    details={"encoding": encoding},
                ) from exc
            if decoded != text:
                raise TemplateValidationError(
                    "POSITIONAL_ENCODING_MISMATCH",
                    f"Rendered positional text changed after {encoding} encode/decode round-trip.",
                    details={"encoding": encoding},
                )

    if forbid_embedded_newlines:
        for ctl_ch in _FORBIDDEN_CONTROL_LINEBREAKS:
            if ctl_ch in text:
                raise TemplateValidationError(
                    "EMBEDDED_NEWLINE_FORBIDDEN",
                    f"Rendered positional text contains forbidden control/line-separator character {ctl_ch!r}.",
                    details={"char": repr(ctl_ch)},
                )
        if line_ending == "\r\n":
            scrubbed = text.replace("\r\n", "")
            if "\n" in scrubbed or "\r" in scrubbed:
                raise TemplateValidationError(
                    "EMBEDDED_NEWLINE_FORBIDDEN",
                    "Rendered positional text contains stray bare CR or LF outside CRLF line endings.",
                )
        elif "\r" in text:
            raise TemplateValidationError(
                "EMBEDDED_NEWLINE_FORBIDDEN",
                "Rendered positional text contains stray CR outside LF line endings.",
            )

    if require_trailing_newline and not text.endswith(line_ending):
        raise TemplateValidationError(
            "MISSING_TRAILING_NEWLINE",
            f"Rendered positional text must end with {line_ending!r}.",
            details={"line_ending": line_ending},
        )

    body = text[:-len(line_ending)] if text.endswith(line_ending) else text
    parsed_lines = body.split(line_ending) if body or text else []

    if len(parsed_lines) != expected_lines:
        raise TemplateValidationError(
            "POSITIONAL_LINE_COUNT_MISMATCH",
            f"Positional template line count mismatch: got {len(parsed_lines)}, expected {expected_lines}.",
            details={"actual_lines": len(parsed_lines), "expected_lines": expected_lines},
        )

    if source_lines is not None and parsed_lines != list(source_lines):
        raise TemplateValidationError(
            "POSITIONAL_ROUNDTRIP_MISMATCH",
            "Parsed positional lines do not match source_lines after round-trip.",
            details={"expected_lines": expected_lines},
        )

    for line_no, expected_val in expected_fields.items():
        if isinstance(line_no, bool) or not isinstance(line_no, int) or not (1 <= line_no <= expected_lines):
            raise TemplateValidationError(
                "POSITIONAL_INDEX_OUT_OF_RANGE",
                f"Expected field line index {line_no!r} is out of 1..{expected_lines} bounds.",
                details={"line": line_no, "expected_lines": expected_lines},
            )
        actual_val = parsed_lines[line_no - 1]
        if actual_val != expected_val:
            raise TemplateValidationError(
                "POSITIONAL_FIELD_MISMATCH",
                f"Positional round-trip mismatch at line {line_no}: expected {expected_val!r}, got {actual_val!r}.",
                details={"line": line_no, "expected": expected_val, "actual": actual_val},
            )

    return parsed_lines


def validate_qms_attachment_file(
    path: str | os.PathLike[str],
    *,
    allowed_exts: Collection[str],
    min_bytes: int = 1,
    check_ole_or_zip: bool = True,
    text_encodings: Sequence[str] = ("utf-8", "gb18030"),
    max_text_bytes: int = MAX_TEXT_ATTACHMENT_BYTES,
) -> dict[str, Any]:
    """Verify a QMS attachment/template file exists, is non-empty, and has valid magic bytes or text encoding."""
    if isinstance(min_bytes, bool) or not isinstance(min_bytes, int) or min_bytes < 1:
        raise TemplateValidationError(
            "INVALID_MIN_BYTES",
            f"min_bytes must be a positive integer >= 1, got {min_bytes!r}.",
            details={"min_bytes": min_bytes},
        )
    if isinstance(max_text_bytes, bool) or not isinstance(max_text_bytes, int) or max_text_bytes < 1:
        raise TemplateValidationError(
            "INVALID_MAX_BYTES",
            f"max_text_bytes must be a positive integer >= 1, got {max_text_bytes!r}.",
            details={"max_text_bytes": max_text_bytes},
        )

    p = Path(path)
    if not p.exists() or not p.is_file():
        raise TemplateValidationError(
            "ATTACHMENT_NOT_FOUND",
            f"QMS attachment file does not exist or is not a regular file: {p}",
            details={"path": str(p)},
        )

    normalized_allowed = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in allowed_exts}
    ext = p.suffix.lower()
    if ext not in normalized_allowed:
        raise TemplateValidationError(
            "ATTACHMENT_INVALID_EXT",
            f"Attachment extension {ext!r} is not allowed; expected one of {sorted(normalized_allowed)}.",
            details={"path": str(p), "ext": ext, "allowed_exts": sorted(normalized_allowed)},
        )

    size = p.stat().st_size
    if size < min_bytes:
        raise TemplateValidationError(
            "ATTACHMENT_EMPTY_OR_TRUNCATED",
            f"Attachment {p.name!r} is too small ({size} bytes < minimum {min_bytes} bytes).",
            details={"path": str(p), "size_bytes": size, "min_bytes": min_bytes},
        )

    with p.open("rb") as fh:
        header = fh.read(16)

    detected_format = "binary"
    if check_ole_or_zip and ext in _OLE2_EXTS:
        if not header.startswith(OLE2_MAGIC):
            raise TemplateValidationError(
                "ATTACHMENT_CORRUPT_MAGIC",
                f"OLE2 attachment {p.name!r} has invalid magic bytes (expected D0CF11E0A1B11AE1, got {header[:8].hex().upper()}).",
                details={"path": str(p), "ext": ext, "header_hex": header[:8].hex()},
            )
        if size < OLE2_MIN_BYTES:
            raise TemplateValidationError(
                "ATTACHMENT_EMPTY_OR_TRUNCATED",
                f"OLE2 attachment {p.name!r} is truncated ({size} bytes < minimum {OLE2_MIN_BYTES}-byte OLE2 header sector).",
                details={"path": str(p), "ext": ext, "size_bytes": size, "min_bytes": OLE2_MIN_BYTES},
            )
        detected_format = "ole2"
    elif check_ole_or_zip and ext in _ZIP_EXTS:
        if not header.startswith(ZIP_MAGIC):
            raise TemplateValidationError(
                "ATTACHMENT_CORRUPT_MAGIC",
                f"OOXML/ZIP attachment {p.name!r} has invalid ZIP magic bytes (header={header[:4].hex().upper()}).",
                details={"path": str(p), "ext": ext, "header_hex": header[:8].hex()},
            )
        try:
            with zipfile.ZipFile(p, "r") as zf:
                bad_member = zf.testzip()
                if bad_member is not None:
                    raise TemplateValidationError(
                        "ATTACHMENT_CORRUPT_MAGIC",
                        f"OOXML/ZIP attachment {p.name!r} failed CRC/integrity check on member {bad_member!r}.",
                        details={"path": str(p), "ext": ext, "corrupt_member": bad_member},
                    )
                if ext in _OOXML_EXTS and "[Content_Types].xml" not in zf.namelist():
                    raise TemplateValidationError(
                        "ATTACHMENT_CORRUPT_MAGIC",
                        f"OOXML attachment {p.name!r} is a ZIP archive missing required '[Content_Types].xml'.",
                        details={"path": str(p), "ext": ext},
                    )
        except TemplateValidationError:
            raise
        except (zipfile.BadZipFile, zlib.error, OSError, RuntimeError) as exc:
            raise TemplateValidationError(
                "ATTACHMENT_CORRUPT_MAGIC",
                f"OOXML/ZIP attachment {p.name!r} is corrupt or unreadable: {exc}",
                details={"path": str(p), "ext": ext},
            ) from exc
        detected_format = "zip"
    elif ext in _TEXT_EXTS:
        if size > max_text_bytes:
            raise TemplateValidationError(
                "ATTACHMENT_TOO_LARGE",
                f"Text attachment {p.name!r} exceeds maximum allowed size ({size} bytes > {max_text_bytes} bytes).",
                details={"path": str(p), "ext": ext, "size_bytes": size, "max_text_bytes": max_text_bytes},
            )
        raw = p.read_bytes()
        if b"\x00" in raw:
            raise TemplateValidationError(
                "ATTACHMENT_CORRUPT_TEXT",
                f"Text attachment {p.name!r} contains NUL bytes (binary/corrupt file).",
                details={"path": str(p), "ext": ext},
            )
        decoded_text: str | None = None
        decoded_with: str | None = None
        if raw.startswith(b"\xef\xbb\xbf"):
            try:
                decoded_text = raw.decode("utf-8-sig", errors="strict")
                decoded_with = "utf-8-sig"
            except UnicodeDecodeError as exc:
                raise TemplateValidationError(
                    "ATTACHMENT_ENCODING_ERROR",
                    f"UTF-8 BOM text attachment {p.name!r} failed strict UTF-8 decode: {exc}",
                    details={"path": str(p), "ext": ext, "encoding": "utf-8-sig"},
                ) from exc
        else:
            for enc in text_encodings:
                try:
                    decoded_text = raw.decode(enc, errors="strict")
                    decoded_with = enc
                    break
                except LookupError as exc:
                    raise TemplateValidationError(
                        "INVALID_ENCODING",
                        f"Unknown text encoding {enc!r}: {exc}",
                        details={"encoding": enc},
                    ) from exc
                except UnicodeDecodeError:
                    continue
        if decoded_text is None or decoded_with is None:
            raise TemplateValidationError(
                "ATTACHMENT_ENCODING_ERROR",
                f"Text attachment {p.name!r} cannot be decoded as any of {list(text_encodings)}.",
                details={"path": str(p), "ext": ext, "encodings": list(text_encodings)},
            )
        if not decoded_text.strip():
            raise TemplateValidationError(
                "ATTACHMENT_CORRUPT_TEXT",
                f"Text attachment {p.name!r} is empty or whitespace-only.",
                details={"path": str(p), "ext": ext},
            )
        detected_format = f"text:{decoded_with}"

    return {
        "path": str(p),
        "ext": ext,
        "size_bytes": size,
        "format": detected_format,
    }
