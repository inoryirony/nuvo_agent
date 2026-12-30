"""Optional zero-API-key local deterministic image utilities for Pulsar ToolGatewayServer.

Exposes 4 strictly opt-in `kind: exec` tools via `--describe` and stdin/stdout JSON:
  1. `image_cutout`     — Local ONNX background removal via `rembg` (+ optional white/solid
                          background, subject auto-crop, and margin padding). Runs locally;
                          downloads model weights on first use unless pre-cached in
                          `PULSAR_REMBG_MODEL_DIR` / `U2NET_HOME` or locked down with
                          `PULSAR_REMBG_OFFLINE=1`.
  2. `image_clean_scan` — Deterministic document/receipt/certificate shadow & lighting cleanup
                          via illumination background division (`cv2` accelerated or pure `Pillow`).
  3. `image_grid_crop`  — Labeled coordinate grid overlay (`action="grid"`) or normalized/pixel/cell
                          crop + optional upscale (`action="crop"`). Pure `Pillow`.
  4. `image_diff`       — Deterministic pixel comparison (`changed_pixel_pct`, `mean_abs_diff`,
                          `max_diff`, `identical`, alpha-aware) + optional side-by-side red diff strip.

This service performs deterministic local pixel/mask transforms only — never generative redrawing.
Directory access fails closed unless `PULSAR_IMAGE_ALLOWED_DIRS`, caller `lane_dir`/`inbox_dir`,
or explicit `PULSAR_IMAGE_ALLOW_UNRESTRICTED=1` is configured.

Usage:
    python -m adapters.office.image_ops --describe
    echo '{"action":"image_diff","arguments":{...}}' | python -m adapters.office.image_ops --invoke
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import io
import json
import math
import os
import re
import stat
import sys
import tempfile
import threading
import warnings
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters._tool_compat import (  # noqa: E402
    inspect_reparse_or_symlink,
    parse_bool,
    reconfigure_utf8_stdio,
    replace_file_atomic,
)

# ---------------------------------------------------------------------------
# Constants, locks & security limits
# ---------------------------------------------------------------------------

ALLOWED_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
)
ALPHA_CAPABLE_EXTENSIONS: frozenset[str] = frozenset({".png", ".webp", ".tif", ".tiff"})

_EXT_TO_PIL_FORMAT: dict[str, str] = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".webp": "WEBP",
    ".bmp": "BMP",
    ".tif": "TIFF",
    ".tiff": "TIFF",
}

MAX_INPUT_BYTES: int = 50 * 1024 * 1024  # 50 MiB
MAX_IMAGE_PIXELS: int = 50_000_000  # 50 megapixels

MAX_UPSCALE: float = 4.0
MAX_PADDING_PCT: float = 0.5
MAX_GRID_DIVISIONS: int = 26

DEFAULT_REMBG_ALLOWED_MODELS: frozenset[str] = frozenset(
    {
        "u2net",
        "u2netp",
        "u2net_human_seg",
        "u2net_cloth_seg",
        "silueta",
        "isnet-general-use",
        "isnet-anime",
        "birefnet-general",
        "birefnet-general-lite",
        "birefnet-portrait",
        "birefnet-dis",
        "birefnet-hrsod",
        "birefnet-cod",
        "birefnet-massive",
    }
)

_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_CELL_REF_RE = re.compile(r"^([A-Za-z])(\d{1,2})$")

_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "white": (255, 255, 255),
    "black": (0, 0, 0),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
    "red": (255, 59, 48),
    "green": (52, 199, 89),
    "blue": (0, 122, 255),
    "yellow": (255, 204, 0),
    "cyan": (0, 199, 190),
    "magenta": (255, 45, 85),
}

_PIL_OPEN_LOCK = threading.Lock()
_REMBG_ENV_LOCK = threading.Lock()


class ImageOpsError(Exception):
    """Structured error surfaced directly as JSON to ToolGatewayServer."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = dict(extra or {})

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "error": self.message,
        }
        payload.update(self.extra)
        return payload


# ---------------------------------------------------------------------------
# Stdio & numeric validation helpers
# ---------------------------------------------------------------------------


def _parse_float(
    value: Any,
    name: str,
    *,
    default: float | None = None,
    min_value: float | None = None,
    max_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if value is None:
        if default is not None:
            return default
        raise ImageOpsError("INVALID_ARGUMENT", f"missing required numeric parameter '{name}'")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be a finite number")
    num = float(value)
    if not math.isfinite(num):
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be a finite number (got {value!r})")
    if strictly_positive and num <= 0.0:
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be > 0")
    if min_value is not None and num < min_value:
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be >= {min_value}")
    if max_value is not None and num > max_value:
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be <= {max_value}")
    return num


def _parse_int(
    value: Any,
    name: str,
    *,
    default: int | None = None,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if value is None:
        if default is not None:
            return default
        raise ImageOpsError("INVALID_ARGUMENT", f"missing required integer parameter '{name}'")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be an integer")
    num = int(value)
    if min_value is not None and num < min_value:
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be >= {min_value}")
    if max_value is not None and num > max_value:
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be <= {max_value}")
    return num


def _parse_color(raw: Any, name: str, *, allow_transparent: bool = False) -> tuple[int, int, int] | None:
    if not isinstance(raw, str) or not raw.strip():
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be a non-empty color string")
    s = raw.strip()
    low = s.lower()
    if low == "transparent":
        if allow_transparent:
            return None
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' does not allow 'transparent'")
    if low in _NAMED_COLORS:
        return _NAMED_COLORS[low]
    if _HEX_COLOR_RE.match(s):
        hx = s[1:]
        if len(hx) == 3:
            hx = "".join(ch * 2 for ch in hx)
        return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16))
    raise ImageOpsError(
        "INVALID_ARGUMENT",
        f"invalid color for '{name}': {raw!r} (expected named color or #RRGGBB)",
    )


# ---------------------------------------------------------------------------
# Path security, allowlist & Windows reparse-tag checks
# ---------------------------------------------------------------------------


def _normalize_platform_path(path: Path) -> Path:
    """Normalize macOS /tmp, /var, /etc system symlinks without following user symlinks."""
    expanded = path.expanduser()
    abs_p = Path(os.path.abspath(str(expanded)))
    if sys.platform == "darwin":
        s = str(abs_p)
        for prefix in ("/tmp", "/var", "/etc"):  # noqa: S108 - macOS /private mount symlink
            if s == prefix or s.startswith(prefix + "/"):
                return Path("/private" + s)
    return abs_p


def _anchor_allowed_root(root: Path) -> Path:
    """Resolve OS mount symlinks above an admin-configured root without resolving root itself."""
    norm = _normalize_platform_path(root)
    if norm == norm.parent:
        return norm
    return norm.parent.resolve(strict=False) / norm.name


_LANE_INTERNAL_BLOCKED = frozenset(
    {
        "sessions",
        "history",
        "worktrees",
        ".git",
        ".pulsar",
        "agents.md",
        "claude.md",
        "soul.md",
        "memory.md",
        "identity.md",
        "user.md",
    }
)


class _LaneScopedDirs(list[tuple[Path, Path]]):
    """Allowed roots strictly scoped to a non-owner caller's lane_dir."""

    def __init__(self, items: Sequence[tuple[Path, Path]], *, lane_pair: tuple[Path, Path]) -> None:
        super().__init__(items)
        self.lane_pair = lane_pair


def _validate_caller_lane_dir(
    raw_dir: str,
    *,
    is_windows: bool | None = None,
    lstat_fn: Callable[[Path], Any] = os.lstat,
) -> tuple[Path, Path]:
    win = (os.name == "nt") if is_windows is None else is_windows
    lane_s = raw_dir.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in {"\r", "\n"} for ch in lane_s):
        raise ImageOpsError("PATH_NOT_ALLOWED", "invalid control character in caller lane_dir")
    slash_norm = lane_s.replace("/", "\\")
    if slash_norm.startswith(("\\\\?\\", "\\\\.\\")) or lane_s.startswith(("\\\\", "//")):
        raise ImageOpsError("PATH_NOT_ALLOWED", "extended or UNC caller lane_dir is forbidden")
    if ".." in [p for p in re.split(r"[\\/]+", lane_s) if p]:
        raise ImageOpsError("PATH_NOT_ALLOWED", "path traversal in caller lane_dir is forbidden")
    if win and re.match(r"^[A-Za-z]:[\\/]", lane_s):
        import ntpath

        norm = ntpath.normpath(slash_norm)
        _, tail = ntpath.splitdrive(norm)
        if not tail.strip("\\"):
            raise ImageOpsError("PATH_NOT_ALLOWED", "drive root is forbidden as caller lane_dir")
        lane_path = Path(norm)
    elif not win and lane_s.startswith("/"):
        norm = os.path.normpath(lane_s)
        if norm == "/":
            raise ImageOpsError("PATH_NOT_ALLOWED", "filesystem root is forbidden as caller lane_dir")
        lane_path = Path(norm)
    else:
        raise ImageOpsError("PATH_NOT_ALLOWED", "caller lane_dir must be an absolute local path")
    if not lane_path.is_absolute() or lane_path.parent == lane_path:
        raise ImageOpsError("PATH_NOT_ALLOWED", "invalid caller lane_dir")
    blocked, _, reason = inspect_reparse_or_symlink(
        lane_path, lstat_fn=lstat_fn, is_windows=win
    )
    if blocked:
        raise ImageOpsError("PATH_NOT_ALLOWED", f"unsafe caller lane_dir: {reason}")
    return (_normalize_platform_path(lane_path), _anchor_allowed_root(lane_path))


def _check_lane_internal_blocked(
    norm_path: Path,
    lane_root: Path,
    *,
    enforce_lane_rules: bool = False,
) -> None:
    if not enforce_lane_rules and "PULSAR_IMAGE_ALLOWED_DIRS" in os.environ:
        return
    try:
        rel = Path(os.path.relpath(str(norm_path), str(lane_root)))
    except ValueError:
        return
    if rel.parts and rel.parts[0] != ".." and rel.parts[0].lower() in _LANE_INTERNAL_BLOCKED:
        raise ImageOpsError(
            "PATH_NOT_ALLOWED",
            f"access to internal lane entry '{rel.parts[0]}' is forbidden",
        )


def _is_within_lane_inbox(norm_path: Path, lane_pair: tuple[Path, Path]) -> bool:
    return _path_is_within(norm_path, lane_pair[0] / "inbox") or _path_is_within(
        norm_path, lane_pair[1] / "inbox"
    )


def _parse_allowed_dirs(
    env: Mapping[str, str] | None = None,
    *,
    caller: Mapping[str, Any] | None = None,
    is_windows: bool | None = None,
) -> list[tuple[Path, Path]] | None:
    """Resolve active allowed root directories as `(normalized_root, parent_resolved_root)` pairs.

    Fail-closed policy:
      1. If `PULSAR_IMAGE_ALLOWED_DIRS` is present in `env` and empty/whitespace:
         Fail-closed (`CONFIG_ERROR`) even if `caller.lane_dir` is provided.
      2. If `caller` provides a non-empty `lane_dir` (isolated non-owner DM/group lane):
         Strictly validate and scope to that `lane_dir` (plus explicit `caller.inbox_dir` if non-empty);
         NEVER union with static `PULSAR_IMAGE_ALLOWED_DIRS` (so `robot-inbox` and sibling lanes stay blocked).
      3. Else if `PULSAR_IMAGE_ALLOWED_DIRS` is present in `env` (Owner / local CLI):
         Split on `;` on Windows, or `;`/`:` on POSIX.
      4. Else if `caller` provides non-empty `inbox_dir`:
         Use that caller root.
      5. Else if `PULSAR_IMAGE_ALLOW_UNRESTRICTED=1` is explicitly set in `env`:
         Return `None` (local standalone CLI debugging opt-out; symlink/extension/size checks still apply).
      6. Otherwise:
         Fail closed with `CONFIG_ERROR`.
    """
    env_map = os.environ if env is None else env
    win = (os.name == "nt") if is_windows is None else is_windows

    def _to_root_pair(raw_dir: str) -> tuple[Path, Path]:
        p = Path(raw_dir)
        return (_normalize_platform_path(p), _anchor_allowed_root(p))

    env_present = "PULSAR_IMAGE_ALLOWED_DIRS" in env_map
    raw_env = str(env_map.get("PULSAR_IMAGE_ALLOWED_DIRS") or "")
    cleaned_env: list[str] = []
    if env_present:
        parts = raw_env.split(";") if win else re.split(r"[;:]", raw_env)
        cleaned_env = [p.strip() for p in parts if p.strip()]
        if not cleaned_env:
            raise ImageOpsError(
                "CONFIG_ERROR",
                "PULSAR_IMAGE_ALLOWED_DIRS is set but empty; refusing path access (fail-closed)",
            )

    raw_lane = caller.get("lane_dir") if caller else None
    if isinstance(raw_lane, str) and raw_lane.strip():
        lane_pair = _validate_caller_lane_dir(raw_lane, is_windows=win)
        scoped_roots: list[tuple[Path, Path]] = [lane_pair]
        raw_inbox = caller.get("inbox_dir") if caller else None
        if isinstance(raw_inbox, str) and raw_inbox.strip():
            scoped_roots.append(_to_root_pair(raw_inbox.strip()))
        return _LaneScopedDirs(scoped_roots, lane_pair=lane_pair)

    if env_present:
        return [_to_root_pair(p) for p in cleaned_env]

    if caller:
        raw_inbox = caller.get("inbox_dir")
        if isinstance(raw_inbox, str) and raw_inbox.strip():
            return [_to_root_pair(raw_inbox.strip())]

    if str(env_map.get("PULSAR_IMAGE_ALLOW_UNRESTRICTED") or "").strip() == "1":
        return None

    raise ImageOpsError(
        "CONFIG_ERROR",
        "no allowed directories configured (fail-closed): set PULSAR_IMAGE_ALLOWED_DIRS, "
        "provide caller lane_dir/inbox_dir, or set PULSAR_IMAGE_ALLOW_UNRESTRICTED=1 for local CLI use",
    )


def _path_is_within(candidate: Path, root: Path) -> bool:
    cand_norm = os.path.normcase(str(candidate))
    root_norm = os.path.normcase(str(root))
    if cand_norm == root_norm:
        return True
    prefix = root_norm if root_norm.endswith(os.sep) else root_norm + os.sep
    return cand_norm.startswith(prefix)


def _match_allowed_root(
    norm_path: Path,
    allowed_dirs: Sequence[tuple[Path, Path] | Path],
) -> Path | None:
    """Match `norm_path` against either normalized root or parent-resolved root."""
    for entry in allowed_dirs:
        if isinstance(entry, tuple):
            norm_root, anchored_root = entry
            if _path_is_within(norm_path, norm_root):
                return norm_root
            if _path_is_within(norm_path, anchored_root):
                return anchored_root
        else:
            if _path_is_within(norm_path, entry):
                return entry
    return None


def _check_components_no_blocked_links(
    target: Path,
    *,
    anchor_root: Path | None = None,
    lstat_fn: Callable[[Path], Any] = os.lstat,
    is_windows: bool | None = None,
) -> None:
    if anchor_root is not None:
        rel = Path(os.path.relpath(str(target), str(anchor_root)))
        if rel.parts and rel.parts[0] == "..":
            raise ImageOpsError("PATH_NOT_ALLOWED", f"path escapes allowed root: {target}")
        nodes: list[Path] = [anchor_root]
        cur = anchor_root
        if str(rel) != ".":
            for part in rel.parts:
                cur = cur / part
                nodes.append(cur)
    else:
        chain = [target, *target.parents]
        nodes = [node for node in reversed(chain) if node != node.parent]

    for node in nodes:
        blocked, st, reason = inspect_reparse_or_symlink(
            node, lstat_fn=lstat_fn, is_windows=is_windows
        )
        if blocked:
            raise ImageOpsError("PATH_NOT_ALLOWED", reason)
        if st is None:
            # Non-existent tail component (e.g. output file or new subdirectory) — stop descending.
            break


def _validate_path(
    raw_path: Any,
    name: str,
    *,
    allowed_dirs: Sequence[tuple[Path, Path] | Path] | None,
    must_exist: bool,
    allowed_extensions: frozenset[str] = ALLOWED_IMAGE_EXTENSIONS,
    lstat_fn: Callable[[Path], Any] = os.lstat,
    is_windows: bool | None = None,
) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ImageOpsError("INVALID_ARGUMENT", f"parameter '{name}' must be a non-empty file path")
    s = raw_path.strip()
    if "\x00" in s:
        raise ImageOpsError("PATH_NOT_ALLOWED", f"parameter '{name}' contains NUL byte")

    norm_path = _normalize_platform_path(Path(s))
    matched_root: Path | None = None
    if allowed_dirs is not None:
        matched_root = _match_allowed_root(norm_path, allowed_dirs)
        if matched_root is None:
            raise ImageOpsError(
                "PATH_NOT_ALLOWED",
                f"path for '{name}' is outside allowed directories: {s}",
            )
        _check_lane_internal_blocked(
            norm_path,
            matched_root,
            enforce_lane_rules=isinstance(allowed_dirs, _LaneScopedDirs),
        )

    _check_components_no_blocked_links(
        norm_path,
        anchor_root=matched_root,
        lstat_fn=lstat_fn,
        is_windows=is_windows,
    )

    ext = norm_path.suffix.lower()
    if ext not in allowed_extensions:
        raise ImageOpsError(
            "UNSUPPORTED_EXTENSION",
            f"unsupported file extension '{ext or '(none)'}' for '{name}'; "
            f"allowed: {', '.join(sorted(allowed_extensions))}",
        )

    if must_exist:
        blocked, st, reason = inspect_reparse_or_symlink(
            norm_path, lstat_fn=lstat_fn, is_windows=is_windows
        )
        if blocked:
            raise ImageOpsError("PATH_NOT_ALLOWED", reason)
        if st is None:
            raise ImageOpsError("FILE_NOT_FOUND", f"input file not found: {norm_path}")
        if not stat.S_ISREG(st.st_mode):
            raise ImageOpsError("INVALID_ARGUMENT", f"input path is not a regular file: {norm_path}")
        if st.st_size > MAX_INPUT_BYTES:
            raise ImageOpsError(
                "FILE_TOO_LARGE",
                f"input file exceeds {MAX_INPUT_BYTES} byte limit ({st.st_size} bytes): {norm_path}",
            )

    return norm_path


def _default_output_path(input_path: Path, suffix: str, *, ext: str = ".png") -> Path:
    return input_path.with_name(f"{input_path.stem}{suffix}{ext}")


def _resolve_and_validate_output_path(
    raw_out: Any,
    *,
    default_input: Path | None,
    default_suffix: str,
    default_ext: str = ".png",
    allowed_dirs: Sequence[tuple[Path, Path] | Path] | None,
    input_paths: Sequence[Path],
    overwrite: bool,
) -> Path:
    lane_pair = allowed_dirs.lane_pair if isinstance(allowed_dirs, _LaneScopedDirs) else None
    if raw_out is None:
        assert default_input is not None
        out_cand = _default_output_path(default_input, default_suffix, ext=default_ext)
        if lane_pair is not None and _is_within_lane_inbox(default_input, lane_pair):
            out_cand = lane_pair[0] / "artifacts" / out_cand.name
        candidate = str(out_cand)
    else:
        candidate = raw_out
    output_path = _validate_path(
        candidate,
        "output_path",
        allowed_dirs=allowed_dirs,
        must_exist=False,
    )
    if lane_pair is not None and _is_within_lane_inbox(output_path, lane_pair):
        raise ImageOpsError(
            "PATH_NOT_ALLOWED",
            "writing inside lane inbox/ is forbidden; write output_path under artifacts/",
        )
    _check_overwrite(output_path, input_paths=input_paths, overwrite=overwrite)
    return output_path


def _check_overwrite(output_path: Path, *, input_paths: Sequence[Path], overwrite: bool) -> None:
    out_norm = os.path.normcase(str(output_path))
    if not overwrite:
        for inp in input_paths:
            if os.path.normcase(str(inp)) == out_norm:
                raise ImageOpsError(
                    "OUTPUT_EXISTS",
                    f"refusing to overwrite input file '{output_path}' without overwrite=true",
                )
        try:
            os.lstat(output_path)
            exists = True
        except FileNotFoundError:
            exists = False
        except OSError as exc:
            raise ImageOpsError("IO_ERROR", f"cannot stat output path '{output_path}': {exc}") from exc
        if exists:
            raise ImageOpsError(
                "OUTPUT_EXISTS",
                f"output file already exists: '{output_path}' (pass overwrite=true or choose a new output_path)",
            )


# ---------------------------------------------------------------------------
# Lazy dependency loading, safe Pillow open, mode normalization & atomic save
# ---------------------------------------------------------------------------


def _import_pillow() -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    try:
        from PIL import (  # ty: ignore[import-not-found]
            Image,
            ImageChops,
            ImageDraw,
            ImageFilter,
            ImageFont,
            ImageMath,
            ImageOps,
        )
    except ImportError as exc:
        raise ImageOpsError(
            "DEPENDENCY_MISSING",
            "Pillow is not installed; install with: pip install pillow",
            extra={
                "missing_packages": ["pillow"],
                "install_hint": "pip install pillow",
            },
        ) from exc
    return Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageMath, ImageOps


def _has_transparency(img: Any) -> bool:
    bands = img.getbands()
    if "A" in bands:
        return True
    info = getattr(img, "info", None)
    return isinstance(info, Mapping) and ("transparency" in info)


def _normalize_mode_for_processing(img: Any, *, preserve_alpha: bool = True) -> Any:
    """Safely normalize CMYK, 16-bit/32-bit integer, float, 1-bit, and palette modes."""
    mode = img.mode
    if mode in ("RGB", "L"):
        return img
    if mode in ("RGBA", "LA"):
        return img if preserve_alpha else _flatten_alpha_to_white(img)
    if mode == "CMYK" or mode in ("YCbCr", "LAB", "HSV"):
        return img.convert("RGB")
    if mode.startswith("I;16"):
        return img.point(lambda v: v * (1.0 / 257.0)).convert("L")
    if mode == "I":
        _lo, hi = img.getextrema()
        if hi > 255:
            scale = 255.0 / float(max(hi, 1))
            return img.point(lambda v, s=scale: v * s).convert("L")
        return img.convert("L")
    if mode == "F":
        return img.convert("L")
    if mode == "1":
        return img.convert("L")
    if mode in ("P", "PA"):
        if _has_transparency(img):
            rgba = img.convert("RGBA")
            return rgba if preserve_alpha else _flatten_alpha_to_white(rgba)
        return img.convert("RGB")
    return img.convert("RGBA" if (preserve_alpha and _has_transparency(img)) else "RGB")


def _flatten_alpha_to_white(img: Any) -> Any:
    """Composite transparent/semi-transparent pixels cleanly onto a white RGB background."""
    Image, _chops, _draw, _flt, _font, _math, _ops = _import_pillow()
    rgba = img.convert("RGBA")
    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    return Image.alpha_composite(bg, rgba).convert("RGB")


def _open_image_safe(path: Path) -> Any:
    """Open an image with POSIX O_NOFOLLOW, byte/pixel decompression-bomb caps, and EXIF transpose."""
    Image, _chops, _draw, _flt, _font, _math, ImageOps = _import_pillow()

    def _decode_from_source(source: Any) -> Any:
        with _PIL_OPEN_LOCK:
            prev_limit = Image.MAX_IMAGE_PIXELS
            Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", Image.DecompressionBombWarning)
                    with Image.open(source) as im:
                        w, h = im.size
                        if w <= 0 or h <= 0:
                            raise ImageOpsError("INVALID_IMAGE", f"invalid image dimensions {w}x{h}: {path}")
                        if w * h > MAX_IMAGE_PIXELS:
                            raise ImageOpsError(
                                "IMAGE_TOO_LARGE",
                                f"image dimensions {w}x{h} ({w * h} pixels) exceed limit {MAX_IMAGE_PIXELS}",
                            )
                        im.load()
                        transposed = ImageOps.exif_transpose(im)
                        return transposed.copy()
            finally:
                Image.MAX_IMAGE_PIXELS = prev_limit

    try:
        if os.name != "nt":
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(str(path), flags)
            except FileNotFoundError as exc:
                raise ImageOpsError("FILE_NOT_FOUND", f"input file not found: {path}") from exc
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ImageOpsError("PATH_NOT_ALLOWED", f"symlink not allowed: {path}") from exc
                raise ImageOpsError("IO_ERROR", f"failed to open input file '{path}': {exc}") from exc
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ImageOpsError("INVALID_ARGUMENT", f"input path is not a regular file: {path}")
                if st.st_size > MAX_INPUT_BYTES:
                    raise ImageOpsError(
                        "FILE_TOO_LARGE",
                        f"input file exceeds {MAX_INPUT_BYTES} byte limit ({st.st_size} bytes): {path}",
                    )
            except BaseException:
                os.close(fd)
                raise
            with os.fdopen(fd, "rb") as fh:
                return _decode_from_source(fh)
        else:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                raise ImageOpsError("INVALID_ARGUMENT", f"input path is not a regular file: {path}")
            if st.st_size > MAX_INPUT_BYTES:
                raise ImageOpsError(
                    "FILE_TOO_LARGE",
                    f"input file exceeds {MAX_INPUT_BYTES} byte limit ({st.st_size} bytes): {path}",
                )
            with open(path, "rb") as fh:
                return _decode_from_source(fh)
    except ImageOpsError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImageOpsError(
            "IMAGE_TOO_LARGE",
            f"image exceeds decompression bomb pixel limit ({MAX_IMAGE_PIXELS}): {exc}",
        ) from exc
    except Exception as exc:
        raise ImageOpsError("INVALID_IMAGE", f"failed to decode image '{path}': {exc}") from exc


def _prepare_image_for_extension(img: Any, ext: str) -> tuple[Any, str, dict[str, Any]]:
    ext_l = ext.lower()
    pil_format = _EXT_TO_PIL_FORMAT.get(ext_l)
    if pil_format is None:
        raise ImageOpsError(
            "UNSUPPORTED_EXTENSION",
            f"unsupported output image extension '{ext_l}'",
        )
    save_kwargs: dict[str, Any] = {}
    out_img = _normalize_mode_for_processing(img, preserve_alpha=(ext_l in ALPHA_CAPABLE_EXTENSIONS))
    if ext_l in (".jpg", ".jpeg"):
        if out_img.mode not in ("RGB", "L"):
            out_img = _flatten_alpha_to_white(out_img) if _has_transparency(out_img) else out_img.convert("RGB")
        save_kwargs["quality"] = 95
        save_kwargs["subsampling"] = 0
    elif ext_l == ".bmp":
        if out_img.mode not in ("RGB", "L"):
            out_img = _flatten_alpha_to_white(out_img) if _has_transparency(out_img) else out_img.convert("RGB")
    elif ext_l == ".webp":
        if out_img.mode not in ("RGB", "RGBA", "L"):
            out_img = out_img.convert("RGBA" if _has_transparency(out_img) else "RGB")
        save_kwargs["quality"] = 95
    elif ext_l == ".png":
        if out_img.mode not in ("RGB", "RGBA", "L", "LA"):
            out_img = out_img.convert("RGBA" if _has_transparency(out_img) else "RGB")
        save_kwargs["optimize"] = False
    return out_img, pil_format, save_kwargs


def _atomic_save_image(
    img: Any,
    output_path: Path,
    *,
    allowed_dirs: Sequence[tuple[Path, Path] | Path] | None,
    overwrite: bool,
) -> int:
    """Atomically save `img` to `output_path` without overwrite TOCTOU races."""
    _validate_path(
        str(output_path),
        "output_path",
        allowed_dirs=allowed_dirs,
        must_exist=False,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # Re-check components after parent creation in case of race.
    _validate_path(
        str(output_path),
        "output_path",
        allowed_dirs=allowed_dirs,
        must_exist=False,
    )

    out_img, pil_format, save_kwargs = _prepare_image_for_extension(img, output_path.suffix)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".image_ops_",
        suffix=output_path.suffix.lower() or ".png",
        dir=str(output_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            out_img.save(fh, format=pil_format, **save_kwargs)
            fh.flush()
            os.fsync(fh.fileno())
            bytes_written = int(os.fstat(fh.fileno()).st_size)

        if not overwrite:
            if os.name == "nt":
                # Windows os.rename atomically fails with FileExistsError if target exists.
                try:
                    os.rename(tmp_path, output_path)
                except FileExistsError as exc:
                    raise ImageOpsError(
                        "OUTPUT_EXISTS",
                        f"output file already exists: '{output_path}' (pass overwrite=true)",
                    ) from exc
            else:
                # POSIX os.link is an atomic no-overwrite publish primitive.
                try:
                    os.link(tmp_path, output_path)
                    tmp_path.unlink(missing_ok=True)
                except FileExistsError as exc:
                    raise ImageOpsError(
                        "OUTPUT_EXISTS",
                        f"output file already exists: '{output_path}' (pass overwrite=true)",
                    ) from exc
                except OSError as exc:
                    if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS):
                        raise
                    # Filesystem does not support hardlinks; fall back to lstat + replace.
                    try:
                        os.lstat(output_path)
                    except FileNotFoundError:
                        replace_file_atomic(tmp_path, output_path, attempts=1)
                    else:
                        raise ImageOpsError(
                            "OUTPUT_EXISTS",
                            f"output file already exists: '{output_path}' (pass overwrite=true)",
                        ) from exc
        else:
            replace_file_atomic(tmp_path, output_path, attempts=5 if os.name == "nt" else 1)

        return bytes_written
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Tool 1: image_cutout
# ---------------------------------------------------------------------------


def _allowed_rembg_models(env: Mapping[str, str] | None = None) -> frozenset[str]:
    env_map = os.environ if env is None else env
    raw = str(env_map.get("PULSAR_REMBG_ALLOWED_MODELS") or "").strip()
    if not raw:
        return DEFAULT_REMBG_ALLOWED_MODELS
    items = [m.strip() for m in re.split(r"[,;]", raw) if m.strip()]
    valid: set[str] = set()
    for m in items:
        if _is_safe_model_token(m):
            valid.add(m)
    return frozenset(valid) if valid else DEFAULT_REMBG_ALLOWED_MODELS


def _is_safe_model_token(model: str) -> bool:
    if not model or model in (".", "..") or model.startswith("."):
        return False
    if ".." in model or "/" in model or "\\" in model or "\x00" in model:
        return False
    return bool(_MODEL_NAME_RE.match(model))


def _resolve_rembg_model_dir(env: Mapping[str, str] | None = None) -> str | None:
    env_map = os.environ if env is None else env
    model_dir = str(env_map.get("PULSAR_REMBG_MODEL_DIR") or "").strip()
    if model_dir:
        return model_dir
    u2net_home = str(env_map.get("U2NET_HOME") or "").strip()
    if u2net_home:
        return u2net_home
    return None


def _import_rembg() -> Any:
    try:
        import rembg  # type: ignore[import-not-found]  # ty: ignore[import-not-found]
    except ImportError as exc:
        raise ImageOpsError(
            "DEPENDENCY_MISSING",
            'rembg is not installed; install with: pip install "rembg[cpu]" pillow',
            extra={
                "missing_packages": ["rembg"],
                "install_hint": 'pip install "rembg[cpu]" pillow',
            },
        ) from exc
    return rembg


def _parse_cutout_args(
    arguments: Mapping[str, Any],
    env_map: Mapping[str, str],
    allowed_dirs: Sequence[tuple[Path, Path] | Path] | None,
) -> dict[str, Any]:
    input_path = _validate_path(
        arguments.get("input_path"),
        "input_path",
        allowed_dirs=allowed_dirs,
        must_exist=True,
    )
    try:
        overwrite = parse_bool(
            arguments.get("overwrite"), default=False, strict=True, field_name="overwrite"
        )
        alpha_matting = parse_bool(
            arguments.get("alpha_matting"), default=False, strict=True, field_name="alpha_matting"
        )
        crop_to_subject = parse_bool(
            arguments.get("crop_to_subject"),
            default=False,
            strict=True,
            field_name="crop_to_subject",
        )
    except ValueError as exc:
        raise ImageOpsError("INVALID_ARGUMENT", str(exc)) from exc

    bg_raw = arguments.get("background") if arguments.get("background") is not None else "transparent"
    bg_rgb = _parse_color(bg_raw, "background", allow_transparent=True)
    bg_label = "transparent" if bg_rgb is None else str(bg_raw).strip()

    model_raw = arguments.get("model") if arguments.get("model") is not None else "u2net"
    if not isinstance(model_raw, str):
        raise ImageOpsError("INVALID_ARGUMENT", f"invalid rembg model name: {model_raw!r}")
    model = model_raw.strip()
    allowed_models = _allowed_rembg_models(env_map)
    if not _is_safe_model_token(model) or model not in allowed_models:
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"unsupported or unsafe rembg model {model!r}; allowed: {', '.join(sorted(allowed_models))}",
        )

    padding_pct = _parse_float(
        arguments.get("padding_pct"),
        "padding_pct",
        default=0.0,
        min_value=0.0,
        max_value=MAX_PADDING_PCT,
    )
    output_path = _resolve_and_validate_output_path(
        arguments.get("output_path"),
        default_input=input_path,
        default_suffix="_cutout",
        default_ext=".png",
        allowed_dirs=allowed_dirs,
        input_paths=[input_path],
        overwrite=overwrite,
    )
    if bg_rgb is None and output_path.suffix.lower() not in ALPHA_CAPABLE_EXTENSIONS:
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"transparent background requires an alpha-capable format ({', '.join(sorted(ALPHA_CAPABLE_EXTENSIONS))}), "
            f"got '{output_path.suffix}'",
        )
    return {
        "input_path": input_path,
        "output_path": output_path,
        "overwrite": overwrite,
        "bg_rgb": bg_rgb,
        "bg_label": bg_label,
        "model": model,
        "alpha_matting": alpha_matting,
        "crop_to_subject": crop_to_subject,
        "padding_pct": padding_pct,
    }


def _verify_rembg_offline_cache(
    env_map: Mapping[str, str], model: str, model_cache_dir: str | None
) -> None:
    if str(env_map.get("PULSAR_REMBG_OFFLINE") or "").strip() != "1":
        return
    cache_root = Path(model_cache_dir) if model_cache_dir else (Path.home() / ".u2net")
    onnx_file = cache_root / f"{model}.onnx"
    if not onnx_file.is_file():
        raise ImageOpsError(
            "MODEL_NOT_CACHED",
            f"PULSAR_REMBG_OFFLINE=1 is enabled and model weight file is not cached at '{onnx_file}'",
            extra={"model": model, "expected_path": str(onnx_file)},
        )


def _invoke_rembg_session(src_img: Any, model: str, alpha_matting: bool) -> Any:
    rembg = _import_rembg()
    remove_kwargs: dict[str, Any] = {}
    if alpha_matting:
        remove_kwargs["alpha_matting"] = True
    try:
        new_session = getattr(rembg, "new_session", None)
        if callable(new_session):
            remove_kwargs["session"] = new_session(model)
        elif model != "u2net":
            raise ImageOpsError(
                "CUTOUT_FAILED",
                f"rembg.new_session is unavailable; cannot select model {model!r}",
            )
        return rembg.remove(src_img, **remove_kwargs)
    except ImageOpsError:
        raise
    except ValueError as exc:
        raise ImageOpsError("INVALID_ARGUMENT", f"rembg rejected parameters/model: {exc}") from exc
    except Exception as exc:
        raise ImageOpsError("CUTOUT_FAILED", f"rembg background removal failed: {exc}") from exc


def _postprocess_cutout(
    Image: Any,
    cut_raw: Any,
    *,
    bg_rgb: tuple[int, int, int] | None,
    crop_to_subject: bool,
    padding_pct: float,
) -> tuple[Any, tuple[int, int, int, int] | None, bool, bool]:
    if isinstance(cut_raw, (bytes, bytearray)):
        with Image.open(io.BytesIO(cut_raw)) as decoded:
            cut_rgba = decoded.convert("RGBA")
    elif hasattr(cut_raw, "convert"):
        cut_rgba = cut_raw.convert("RGBA")
    else:
        raise ImageOpsError(
            "CUTOUT_FAILED", f"unexpected return type from rembg.remove: {type(cut_raw).__name__}"
        )

    alpha_band = cut_rgba.getchannel("A")
    # Use slight threshold to ignore faint halo noise, falling back to any non-zero alpha.
    subject_bbox = alpha_band.point(lambda a: 255 if a > 10 else 0, mode="L").getbbox()
    if subject_bbox is None:
        subject_bbox = alpha_band.getbbox()

    empty_subject = subject_bbox is None
    cropped = bool(crop_to_subject and not empty_subject)
    if cropped and subject_bbox is not None:
        cut_rgba = cut_rgba.crop(subject_bbox)

    if padding_pct > 0.0:
        pad = int(round(max(cut_rgba.width, cut_rgba.height) * padding_pct))
        if pad > 0:
            new_w = cut_rgba.width + 2 * pad
            new_h = cut_rgba.height + 2 * pad
            if new_w * new_h > MAX_IMAGE_PIXELS:
                raise ImageOpsError(
                    "IMAGE_TOO_LARGE",
                    f"padded output dimensions {new_w}x{new_h} exceed pixel limit {MAX_IMAGE_PIXELS}",
                )
            padded = Image.new("RGBA", (new_w, new_h), (0, 0, 0, 0))
            padded.paste(cut_rgba, (pad, pad))
            cut_rgba = padded

    if bg_rgb is None:
        return cut_rgba, subject_bbox, empty_subject, cropped
    bg_canvas = Image.new("RGBA", cut_rgba.size, (bg_rgb[0], bg_rgb[1], bg_rgb[2], 255))
    final_img = Image.alpha_composite(bg_canvas, cut_rgba).convert("RGB")
    return final_img, subject_bbox, empty_subject, cropped


def run_image_cutout(
    arguments: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    caller: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    env_map = os.environ if env is None else env
    allowed_dirs = _parse_allowed_dirs(env_map, caller=caller)
    opts = _parse_cutout_args(arguments, env_map, allowed_dirs)
    Image, _chops, _draw, _flt, _font, _math, _ops = _import_pillow()
    model_cache_dir = _resolve_rembg_model_dir(env_map)
    _verify_rembg_offline_cache(env_map, opts["model"], model_cache_dir)

    src_img = _normalize_mode_for_processing(_open_image_safe(opts["input_path"]), preserve_alpha=True)
    in_size = [src_img.width, src_img.height]

    # danielgatis/rembg's new_session(model_name, *args, **kwargs) exposes no model_dir
    # argument and strictly reads U2NET_HOME (precedence over REMBG_HOME) from os.environ;
    # serialize temporary override behind _REMBG_ENV_LOCK and always restore afterward.
    with _REMBG_ENV_LOCK:
        had_prev = "U2NET_HOME" in os.environ
        prev_u2net = os.environ.get("U2NET_HOME")
        if model_cache_dir:
            os.environ["U2NET_HOME"] = model_cache_dir
        try:
            cut_raw = _invoke_rembg_session(src_img, opts["model"], opts["alpha_matting"])
        finally:
            if model_cache_dir:
                if had_prev and prev_u2net is not None:
                    os.environ["U2NET_HOME"] = prev_u2net
                else:
                    os.environ.pop("U2NET_HOME", None)

    final_img, subject_bbox, empty_subject, cropped = _postprocess_cutout(
        Image,
        cut_raw,
        bg_rgb=opts["bg_rgb"],
        crop_to_subject=opts["crop_to_subject"],
        padding_pct=opts["padding_pct"],
    )
    bytes_written = _atomic_save_image(
        final_img,
        opts["output_path"],
        allowed_dirs=allowed_dirs,
        overwrite=opts["overwrite"],
    )

    res: dict[str, Any] = {
        "ok": True,
        "tool": "image_cutout",
        "input_path": str(opts["input_path"]),
        "output_path": str(opts["output_path"]),
        "input_size": in_size,
        "output_size": [final_img.width, final_img.height],
        "background": opts["bg_label"],
        "model": opts["model"],
        "alpha_matting": opts["alpha_matting"],
        "crop_to_subject": opts["crop_to_subject"],
        "cropped": cropped,
        "empty_subject": empty_subject,
        "padding_pct": opts["padding_pct"],
        "subject_bbox": list(subject_bbox) if subject_bbox is not None else None,
        "bytes_written": bytes_written,
    }
    if model_cache_dir:
        res["model_cache_dir"] = model_cache_dir
    return res


# ---------------------------------------------------------------------------
# Tool 2: image_clean_scan
# ---------------------------------------------------------------------------


def _otsu_threshold(gray_img: Any) -> int:
    """Compute deterministic Otsu threshold from a Pillow 'L' image histogram.

    Class 0 (ink) is `[0..t]`; class 1 (paper) is `[t+1..255]`.
    When multiple consecutive `t` values tie for maximum between-class variance (e.g., clean
    bimodal `0/255` or `20/240` images), returns the midpoint of the optimal plateau.
    """
    hist = gray_img.histogram()
    total = sum(hist)
    if total <= 0:
        return 128
    sum_all = sum(i * hist[i] for i in range(256))
    sum_b = 0.0
    w_b = 0
    max_var = -1.0
    best_ts: list[int] = []
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        var_between = float(w_b) * float(w_f) * (m_b - m_f) ** 2
        if var_between > max_var + 1e-9:
            max_var = var_between
            best_ts = [t]
        elif abs(var_between - max_var) <= 1e-9:
            best_ts.append(t)
    if not best_ts:
        return 128
    return sum(best_ts) // len(best_ts)


def _estimate_deskew_angle(img: Any) -> float:
    """Estimate small document skew angle in [-10, +10] deg via horizontal projection variance."""
    Image, _chops, _draw, _flt, _font, _math, _ops = _import_pillow()
    gray = img.convert("L")
    max_side = 360
    if max(gray.width, gray.height) > max_side:
        scale = max_side / float(max(gray.width, gray.height))
        nw = max(1, min(gray.width, int(round(gray.width * scale))))
        nh = max(1, min(gray.height, int(round(gray.height * scale))))
        gray = gray.resize((nw, nh), Image.Resampling.BILINEAR)
    thresh = _otsu_threshold(gray)
    # Class 0: ink pixels (`p <= thresh`) become 1, class 1: paper (`p > thresh`) becomes 0.
    binary = gray.point(lambda p: 1 if p <= thresh else 0, mode="L")
    w, h = binary.size

    def _score_angle(angle: float) -> float:
        rot = binary.rotate(angle, resample=Image.Resampling.NEAREST, expand=False, fillcolor=0)
        data = rot.tobytes()
        total_sq = 0.0
        for row_idx in range(h):
            row_start = row_idx * w
            row_sum = sum(data[row_start : row_start + w])
            total_sq += float(row_sum * row_sum)
        return total_sq

    base_score = _score_angle(0.0)
    if base_score <= 0.0:
        return 0.0

    best_angle = 0.0
    best_score = base_score
    for deg in range(-10, 11):
        if deg == 0:
            continue
        sc = _score_angle(float(deg))
        if sc > best_score:
            best_score = sc
            best_angle = float(deg)

    # Fine refine around best_angle in 0.25-deg steps.
    center = best_angle
    for step in (-0.75, -0.5, -0.25, 0.25, 0.5, 0.75):
        cand = center + step
        if cand < -12.0 or cand > 12.0:
            continue
        sc = _score_angle(cand)
        if sc > best_score:
            best_score = sc
            best_angle = cand

    if abs(best_angle) < 0.5 or best_score <= base_score * 1.05:
        return 0.0
    return round(best_angle, 2)


def _divide_band_pillow(band: Any, bg_band: Any, ImageMath: Any) -> Any:
    if hasattr(ImageMath, "lambda_eval"):
        return ImageMath.lambda_eval(
            lambda a: a["convert"](
                a["min"](
                    a["max"](a["float"](a["src"]) * 255.0 / a["max"](a["float"](a["bg"]), 1.0), 0.0),
                    255.0,
                ),
                "L",
            ),
            src=band,
            bg=bg_band,
        )
    return ImageMath.eval(
        'convert(min(max(float(src) * 255.0 / max(float(bg), 1.0), 0.0), 255.0), "L")',
        src=band,
        bg=bg_band,
    )


def _safe_downscale_size(w: int, h: int, *, target_short: float, max_long: float = 2048.0) -> tuple[int, int]:
    """Compute safe downscaled `(sw, sh)` without EVER upscaling either axis."""
    short_side = min(w, h)
    long_side = max(w, h)
    down_scale = max(1.0, short_side / target_short, long_side / max_long)
    sw = max(1, min(w, int(round(w / down_scale))))
    sh = max(1, min(h, int(round(h / down_scale))))
    if sw * sh > MAX_IMAGE_PIXELS:
        shrink = math.sqrt(MAX_IMAGE_PIXELS / float(sw * sh)) * 0.95
        sw = max(1, min(sw, int(sw * shrink)))
        sh = max(1, min(sh, int(sh * shrink)))
    return sw, sh


def _normalize_illumination_pillow(rgb_img: Any) -> Any:
    """Pure-Pillow illumination background division (zero cv2/numpy required)."""
    Image, _chops, _draw, ImageFilter, _font, ImageMath, _ops = _import_pillow()
    w, h = rgb_img.size
    sw, sh = _safe_downscale_size(w, h, target_short=240.0)
    small = rgb_img if (sw == w and sh == h) else rgb_img.resize((sw, sh), Image.Resampling.BILINEAR)

    # MaxFilter erases dark text strokes without blurring original text; GaussianBlur smooths shadow field.
    max_k = max(3, min(15, (min(sw, sh) // 20) | 1))
    if max_k % 2 == 0:
        max_k += 1
    blur_r = max(4.0, min(28.0, max(sw, sh) / 10.0 if min(sw, sh) < 16 else min(sw, sh) / 10.0))

    bg_small = small.filter(ImageFilter.MaxFilter(size=max_k)).filter(
        ImageFilter.GaussianBlur(radius=blur_r)
    )
    bg_full = bg_small if (sw == w and sh == h) else bg_small.resize((w, h), Image.Resampling.BILINEAR)

    src_bands = rgb_img.split()
    bg_bands = bg_full.split()
    out_bands = [_divide_band_pillow(sb, bb, ImageMath) for sb, bb in zip(src_bands, bg_bands, strict=True)]
    return Image.merge(rgb_img.mode, out_bands)


def _normalize_illumination_cv2(rgb_img: Any) -> tuple[Any, bool]:
    """OpenCV-accelerated illumination background division; returns `(img, used_cv2)`."""
    try:
        import cv2  # type: ignore[import-not-found]  # ty: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]  # ty: ignore[import-not-found]
    except ImportError:
        return _normalize_illumination_pillow(rgb_img), False

    Image, _chops, _draw, _flt, _font, _math, _ops = _import_pillow()
    arr = np.asarray(rgb_img, dtype=np.uint8)
    h, w = arr.shape[:2]
    sw, sh = _safe_downscale_size(w, h, target_short=320.0)

    small = arr if (sw == w and sh == h) else cv2.resize(arr, (sw, sh), interpolation=cv2.INTER_AREA)
    dilate_k = max(3, min(19, (min(sw, sh) // 18) | 1))
    if dilate_k % 2 == 0:
        dilate_k += 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (dilate_k, dilate_k))
    dilated = cv2.dilate(small, kernel)

    blur_base = max(sw, sh) // 5 if min(sw, sh) < 16 else min(sw, sh) // 5
    blur_k = max(5, min(61, blur_base | 1))
    if blur_k % 2 == 0:
        blur_k += 1
    bg_small = cv2.GaussianBlur(dilated, (blur_k, blur_k), 0)
    bg_full = bg_small if (sw == w and sh == h) else cv2.resize(bg_small, (w, h), interpolation=cv2.INTER_LINEAR)

    # In-place float32 operations keep peak memory minimal on high-res scans.
    arr_f = arr.astype(np.float32)
    arr_f *= 255.0
    bg_f = bg_full.astype(np.float32)
    np.maximum(bg_f, 1.0, out=bg_f)
    arr_f /= bg_f
    np.clip(arr_f, 0.0, 255.0, out=arr_f)
    return Image.fromarray(arr_f.astype(np.uint8), mode=rgb_img.mode), True


def run_image_clean_scan(
    arguments: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    caller: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    allowed_dirs = _parse_allowed_dirs(env, caller=caller)
    input_path = _validate_path(
        arguments.get("input_path"),
        "input_path",
        allowed_dirs=allowed_dirs,
        must_exist=True,
    )
    try:
        overwrite = parse_bool(
            arguments.get("overwrite"), default=False, strict=True, field_name="overwrite"
        )
        auto_contrast = parse_bool(
            arguments.get("auto_contrast"), default=True, strict=True, field_name="auto_contrast"
        )
        deskew = parse_bool(
            arguments.get("deskew"), default=False, strict=True, field_name="deskew"
        )
    except ValueError as exc:
        raise ImageOpsError("INVALID_ARGUMENT", str(exc)) from exc
    mode_raw = arguments.get("mode") if arguments.get("mode") is not None else "color"
    if not isinstance(mode_raw, str) or mode_raw.strip().lower() not in ("color", "grayscale", "bw"):
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"parameter 'mode' must be one of 'color', 'grayscale', 'bw' (got {mode_raw!r})",
        )
    mode = mode_raw.strip().lower()

    shadow_strength = _parse_float(
        arguments.get("shadow_strength"),
        "shadow_strength",
        default=1.0,
        min_value=0.0,
        max_value=1.0,
    )
    bw_threshold: int | None = None
    if arguments.get("bw_threshold") is not None:
        bw_threshold = _parse_int(
            arguments.get("bw_threshold"),
            "bw_threshold",
            min_value=1,
            max_value=254,
        )

    output_path = _resolve_and_validate_output_path(
        arguments.get("output_path"),
        default_input=input_path,
        default_suffix="_clean",
        default_ext=".png",
        allowed_dirs=allowed_dirs,
        input_paths=[input_path],
        overwrite=overwrite,
    )

    Image, _chops, _draw, _flt, _font, _math, ImageOps = _import_pillow()
    src_img = _open_image_safe(input_path)
    in_size = [src_img.width, src_img.height]

    # Composite transparent inputs onto white so transparent regions don't become pitch black.
    flat = _normalize_mode_for_processing(src_img, preserve_alpha=False)
    work = flat.convert("RGB") if mode == "color" else flat.convert("L")

    # Normalize illumination BEFORE deskew so shadows don't break Otsu and white rotated corners
    # don't distort background estimation.
    if shadow_strength > 0.0:
        cleaned, used_cv2 = _normalize_illumination_cv2(work)
        if shadow_strength < 1.0:
            cleaned = Image.blend(work, cleaned, shadow_strength)
        backend = "cv2" if used_cv2 else "pillow"
    else:
        cleaned = work
        backend = "none"

    deskew_angle = 0.0
    if deskew:
        deskew_angle = _estimate_deskew_angle(cleaned)
        if deskew_angle != 0.0:
            fill = (255, 255, 255) if cleaned.mode == "RGB" else 255
            cleaned = cleaned.rotate(
                deskew_angle,
                resample=Image.Resampling.BICUBIC,
                expand=False,
                fillcolor=fill,
            )

    if auto_contrast:
        cleaned = ImageOps.autocontrast(cleaned, cutoff=(0.5, 1.0))

    applied_bw_threshold: int | None = None
    if mode == "bw":
        gray_cleaned = cleaned.convert("L")
        applied_bw_threshold = bw_threshold if bw_threshold is not None else _otsu_threshold(gray_cleaned)
        # Class 0 = [0..t] (ink -> 0), Class 1 = [t+1..255] (paper -> 255).
        cleaned = gray_cleaned.point(lambda p: 255 if p > applied_bw_threshold else 0, mode="L")

    bytes_written = _atomic_save_image(
        cleaned,
        output_path,
        allowed_dirs=allowed_dirs,
        overwrite=overwrite,
    )

    res: dict[str, Any] = {
        "ok": True,
        "tool": "image_clean_scan",
        "input_path": str(input_path),
        "output_path": str(output_path),
        "input_size": in_size,
        "output_size": [cleaned.width, cleaned.height],
        "mode": mode,
        "shadow_strength": shadow_strength,
        "auto_contrast": auto_contrast,
        "deskew": deskew,
        "deskew_angle_deg": deskew_angle,
        "backend": backend,
        "bytes_written": bytes_written,
    }
    if applied_bw_threshold is not None:
        res["bw_threshold"] = applied_bw_threshold
    return res


# ---------------------------------------------------------------------------
# Tool 3: image_grid_crop
# ---------------------------------------------------------------------------


def _draw_label_pill(
    draw: Any,
    xy: tuple[int, int],
    text: str,
    *,
    font: Any,
    bg_rgba: tuple[int, int, int, int],
    fg_rgba: tuple[int, int, int, int],
) -> None:
    x, y = xy
    bbox = draw.textbbox((x, y), text, font=font)
    pad_x, pad_y = 3, 2
    draw.rectangle(
        [bbox[0] - pad_x, bbox[1] - pad_y, bbox[2] + pad_x, bbox[3] + pad_y],
        fill=bg_rgba,
    )
    draw.text((x, y), text, fill=fg_rgba, font=font)


def _run_grid_overlay(
    src_img: Any,
    arguments: Mapping[str, Any],
    *,
    input_path: Path,
    output_path: Path,
    allowed_dirs: Sequence[tuple[Path, Path] | Path] | None,
    overwrite: bool,
) -> dict[str, Any]:
    Image, _chops, ImageDraw, _flt, ImageFont, _math, _ops = _import_pillow()

    cols = _parse_int(
        arguments.get("cols"),
        "cols",
        default=6,
        min_value=1,
        max_value=MAX_GRID_DIVISIONS,
    )
    rows = _parse_int(
        arguments.get("rows"),
        "rows",
        default=6,
        min_value=1,
        max_value=MAX_GRID_DIVISIONS,
    )
    label_style_raw = arguments.get("label_style") if arguments.get("label_style") is not None else "alphanumeric"
    if not isinstance(label_style_raw, str) or label_style_raw.strip().lower() not in (
        "alphanumeric",
        "pixels",
        "both",
    ):
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"parameter 'label_style' must be 'alphanumeric', 'pixels', or 'both' (got {label_style_raw!r})",
        )
    label_style = label_style_raw.strip().lower()

    color_raw = arguments.get("line_color") if arguments.get("line_color") is not None else "#FF3B30"
    rgb = _parse_color(color_raw, "line_color", allow_transparent=False)
    assert rgb is not None
    opacity = _parse_float(
        arguments.get("line_opacity"),
        "line_opacity",
        default=0.45,
        min_value=0.05,
        max_value=1.0,
    )

    base = _normalize_mode_for_processing(src_img, preserve_alpha=True).convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    line_alpha = max(15, min(255, int(round(opacity * 255))))
    line_rgba = (rgb[0], rgb[1], rgb[2], line_alpha)
    pill_bg = (0, 0, 0, min(220, max(130, line_alpha + 80)))
    pill_fg = (255, 255, 255, 245)

    cell_w = w / float(cols)
    cell_h = h / float(rows)
    line_w = max(1, min(3, int(round(min(w, h) / 600.0))))

    for c in range(1, cols):
        x = int(round(c * cell_w))
        draw.line([(x, 0), (x, h - 1)], fill=line_rgba, width=line_w)
    for r in range(1, rows):
        y = int(round(r * cell_h))
        draw.line([(0, y), (w - 1, y)], fill=line_rgba, width=line_w)

    # Outer border
    draw.rectangle([0, 0, w - 1, h - 1], outline=line_rgba, width=line_w)

    if label_style in ("alphanumeric", "both"):
        for r in range(rows):
            for c in range(cols):
                lbl = f"{chr(ord('A') + c)}{r + 1}"
                lx = int(round(c * cell_w)) + 4
                ly = int(round(r * cell_h)) + 4
                if lx + 16 < w and ly + 12 < h:
                    _draw_label_pill(draw, (lx, ly), lbl, font=font, bg_rgba=pill_bg, fg_rgba=pill_fg)

    if label_style in ("pixels", "both"):
        for c in range(cols):
            x = int(round(c * cell_w))
            tx = min(max(2, x + 2), max(2, w - 36))
            ty = max(2, h - 16) if label_style == "both" else 4
            _draw_label_pill(draw, (tx, ty), f"x={x}", font=font, bg_rgba=pill_bg, fg_rgba=pill_fg)
        for r in range(rows):
            y = int(round(r * cell_h))
            tx = max(2, w - 40) if label_style == "both" else 4
            ty = min(max(2, y + 2), max(2, h - 14))
            _draw_label_pill(draw, (tx, ty), f"y={y}", font=font, bg_rgba=pill_bg, fg_rgba=pill_fg)

    composited = Image.alpha_composite(base, overlay)
    out_img = composited if output_path.suffix.lower() in ALPHA_CAPABLE_EXTENSIONS else composited.convert("RGB")

    bytes_written = _atomic_save_image(
        out_img,
        output_path,
        allowed_dirs=allowed_dirs,
        overwrite=overwrite,
    )

    return {
        "ok": True,
        "tool": "image_grid_crop",
        "action": "grid",
        "input_path": str(input_path),
        "output_path": str(output_path),
        "input_size": [w, h],
        "output_size": [out_img.width, out_img.height],
        "cols": cols,
        "rows": rows,
        "col_labels": [chr(ord("A") + c) for c in range(cols)],
        "row_labels": list(range(1, rows + 1)),
        "cell_width_px": round(cell_w, 2),
        "cell_height_px": round(cell_h, 2),
        "label_style": label_style,
        "bytes_written": bytes_written,
    }


def _parse_norm_crop_box(
    norm_box: Any, width: int, height: int
) -> tuple[int, int, int, int]:
    if isinstance(norm_box, Sequence) and not isinstance(norm_box, (str, bytes)) and len(norm_box) == 4:
        x0 = _parse_float(norm_box[0], "norm_box[0]", min_value=0.0, max_value=1.0)
        y0 = _parse_float(norm_box[1], "norm_box[1]", min_value=0.0, max_value=1.0)
        x1 = _parse_float(norm_box[2], "norm_box[2]", min_value=0.0, max_value=1.0)
        y1 = _parse_float(norm_box[3], "norm_box[3]", min_value=0.0, max_value=1.0)
    elif isinstance(norm_box, Mapping):
        if "x1" in norm_box or "y1" in norm_box:
            x0 = _parse_float(norm_box.get("x0"), "norm_box.x0", min_value=0.0, max_value=1.0)
            y0 = _parse_float(norm_box.get("y0"), "norm_box.y0", min_value=0.0, max_value=1.0)
            x1 = _parse_float(norm_box.get("x1"), "norm_box.x1", min_value=0.0, max_value=1.0)
            y1 = _parse_float(norm_box.get("y1"), "norm_box.y1", min_value=0.0, max_value=1.0)
        else:
            x0 = _parse_float(norm_box.get("x"), "norm_box.x", min_value=0.0, max_value=1.0)
            y0 = _parse_float(norm_box.get("y"), "norm_box.y", min_value=0.0, max_value=1.0)
            nw = _parse_float(norm_box.get("w"), "norm_box.w", strictly_positive=True, max_value=1.0)
            nh = _parse_float(norm_box.get("h"), "norm_box.h", strictly_positive=True, max_value=1.0)
            x1 = min(1.0, x0 + nw)
            y1 = min(1.0, y0 + nh)
    else:
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            "norm_box must be a 4-element array [x0, y0, x1, y1] or object {x0,y0,x1,y1}/{x,y,w,h}",
        )
    if x1 <= x0 or y1 <= y0:
        raise ImageOpsError("INVALID_ARGUMENT", "norm_box must have x1 > x0 and y1 > y0")
    return (
        int(math.floor(x0 * width)),
        int(math.floor(y0 * height)),
        int(math.ceil(x1 * width)),
        int(math.ceil(y1 * height)),
    )


def _parse_pixel_crop_box(
    pixel_box: Any, arguments: Mapping[str, Any]
) -> tuple[int, int, int, int]:
    if pixel_box is not None:
        if not isinstance(pixel_box, Sequence) or isinstance(pixel_box, (str, bytes)) or len(pixel_box) != 4:
            raise ImageOpsError("INVALID_ARGUMENT", "pixel_box must be a 4-element integer array [x, y, w, h]")
        px = _parse_int(pixel_box[0], "pixel_box[0]", min_value=0)
        py = _parse_int(pixel_box[1], "pixel_box[1]", min_value=0)
        pw = _parse_int(pixel_box[2], "pixel_box[2]", min_value=1)
        ph = _parse_int(pixel_box[3], "pixel_box[3]", min_value=1)
    else:
        px = _parse_int(arguments.get("x"), "x", min_value=0)
        py = _parse_int(arguments.get("y"), "y", min_value=0)
        pw = _parse_int(arguments.get("w"), "w", min_value=1)
        ph = _parse_int(arguments.get("h"), "h", min_value=1)
    return px, py, px + pw, py + ph


def _parse_cell_crop_box(
    cell_ref: Any, arguments: Mapping[str, Any], width: int, height: int
) -> tuple[int, int, int, int]:
    if not isinstance(cell_ref, str) or not _CELL_REF_RE.match(cell_ref.strip()):
        raise ImageOpsError("INVALID_ARGUMENT", f"invalid grid cell reference: {cell_ref!r} (expected e.g. 'B2')")
    cols = _parse_int(arguments.get("cols"), "cols", default=6, min_value=1, max_value=MAX_GRID_DIVISIONS)
    rows = _parse_int(arguments.get("rows"), "rows", default=6, min_value=1, max_value=MAX_GRID_DIVISIONS)
    m = _CELL_REF_RE.match(cell_ref.strip())
    assert m is not None
    col_idx = ord(m.group(1).upper()) - ord("A")
    row_idx = int(m.group(2)) - 1
    if col_idx < 0 or col_idx >= cols or row_idx < 0 or row_idx >= rows:
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"cell {cell_ref!r} out of bounds for {cols}x{rows} grid",
        )
    return (
        int(math.floor(col_idx * width / float(cols))),
        int(math.floor(row_idx * height / float(rows))),
        int(math.ceil((col_idx + 1) * width / float(cols))),
        int(math.ceil((row_idx + 1) * height / float(rows))),
    )


def _resolve_crop_box(
    arguments: Mapping[str, Any],
    *,
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    norm_box = arguments.get("norm_box")
    pixel_box = arguments.get("pixel_box")
    cell_ref = arguments.get("cell")
    has_xywh = any(arguments.get(k) is not None for k in ("x", "y", "w", "h"))

    provided = sum(
        1 for flag in (norm_box is not None, pixel_box is not None, cell_ref is not None, has_xywh) if flag
    )
    if provided == 0:
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            "action='crop' requires one of: norm_box ([x0,y0,x1,y1]), pixel_box ([x,y,w,h]), x/y/w/h, or cell (e.g. 'B2')",
        )
    if provided > 1:
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            "provide only one crop selector among norm_box, pixel_box, x/y/w/h, or cell",
        )

    if norm_box is not None:
        left, top, right, bottom = _parse_norm_crop_box(norm_box, width, height)
    elif pixel_box is not None or has_xywh:
        left, top, right, bottom = _parse_pixel_crop_box(pixel_box, arguments)
    else:
        left, top, right, bottom = _parse_cell_crop_box(cell_ref, arguments, width, height)

    # Reject completely out-of-bounds boxes BEFORE clamping so they never collapse to a bogus 1x1 corner.
    if left >= width or top >= height or right <= 0 or bottom <= 0:
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"crop box [{left}, {top}, {right}, {bottom}] is outside image bounds {width}x{height}",
        )
    left = max(0, min(left, width))
    top = max(0, min(top, height))
    right = max(0, min(right, width))
    bottom = max(0, min(bottom, height))
    if right <= left or bottom <= top:
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"resolved crop box [{left}, {top}, {right}, {bottom}] is empty for image size {width}x{height}",
        )
    return left, top, right, bottom


def _run_crop(
    src_img: Any,
    arguments: Mapping[str, Any],
    *,
    input_path: Path,
    output_path: Path,
    allowed_dirs: Sequence[tuple[Path, Path] | Path] | None,
    overwrite: bool,
) -> dict[str, Any]:
    Image, _chops, _draw, _flt, _font, _math, _ops = _import_pillow()

    upscale = _parse_float(
        arguments.get("upscale"),
        "upscale",
        default=1.0,
        min_value=1.0,
        max_value=MAX_UPSCALE,
    )
    box = _resolve_crop_box(arguments, width=src_img.width, height=src_img.height)
    norm_src = _normalize_mode_for_processing(
        src_img,
        preserve_alpha=(output_path.suffix.lower() in ALPHA_CAPABLE_EXTENSIONS),
    )
    cropped = norm_src.crop(box)
    crop_size = [cropped.width, cropped.height]

    out_img = cropped
    if upscale > 1.0:
        new_w = max(1, int(round(cropped.width * upscale)))
        new_h = max(1, int(round(cropped.height * upscale)))
        if new_w * new_h > MAX_IMAGE_PIXELS:
            raise ImageOpsError(
                "IMAGE_TOO_LARGE",
                f"upscaled crop dimensions {new_w}x{new_h} exceed pixel limit {MAX_IMAGE_PIXELS}",
            )
        out_img = cropped.resize((new_w, new_h), Image.Resampling.LANCZOS)

    bytes_written = _atomic_save_image(
        out_img,
        output_path,
        allowed_dirs=allowed_dirs,
        overwrite=overwrite,
    )

    return {
        "ok": True,
        "tool": "image_grid_crop",
        "action": "crop",
        "input_path": str(input_path),
        "output_path": str(output_path),
        "input_size": [src_img.width, src_img.height],
        "crop_box_px": list(box),
        "crop_size": crop_size,
        "output_size": [out_img.width, out_img.height],
        "upscale": upscale,
        "bytes_written": bytes_written,
    }


def run_image_grid_crop(
    arguments: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    caller: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    allowed_dirs = _parse_allowed_dirs(env, caller=caller)
    input_path = _validate_path(
        arguments.get("input_path"),
        "input_path",
        allowed_dirs=allowed_dirs,
        must_exist=True,
    )
    try:
        overwrite = parse_bool(
            arguments.get("overwrite"), default=False, strict=True, field_name="overwrite"
        )
    except ValueError as exc:
        raise ImageOpsError("INVALID_ARGUMENT", str(exc)) from exc
    action_raw = arguments.get("action")
    if not isinstance(action_raw, str) or action_raw.strip().lower() not in ("grid", "crop"):
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"parameter 'action' must be 'grid' or 'crop' (got {action_raw!r})",
        )
    sub_action = action_raw.strip().lower()

    output_path = _resolve_and_validate_output_path(
        arguments.get("output_path"),
        default_input=input_path,
        default_suffix="_grid" if sub_action == "grid" else "_crop",
        default_ext=".png",
        allowed_dirs=allowed_dirs,
        input_paths=[input_path],
        overwrite=overwrite,
    )

    src_img = _open_image_safe(input_path)
    if sub_action == "grid":
        return _run_grid_overlay(
            src_img,
            arguments,
            input_path=input_path,
            output_path=output_path,
            allowed_dirs=allowed_dirs,
            overwrite=overwrite,
        )
    return _run_crop(
        src_img,
        arguments,
        input_path=input_path,
        output_path=output_path,
        allowed_dirs=allowed_dirs,
        overwrite=overwrite,
    )


# ---------------------------------------------------------------------------
# Tool 4: image_diff
# ---------------------------------------------------------------------------


def _composite_for_visual_display(img: Any) -> Any:
    """Composite RGBA onto a neutral light-gray backdrop for visual side-by-side display."""
    Image, _chops, _draw, _flt, _font, _math, _ops = _import_pillow()
    if img.mode == "RGBA":
        backdrop = Image.new("RGBA", img.size, (220, 220, 224, 255))
        return Image.alpha_composite(backdrop, img).convert("RGB")
    return img.convert("RGB")


def _max_channel_band(diff_img: Any, ImageChops: Any) -> Any:
    bands = diff_img.split()
    acc = bands[0]
    for b in bands[1:]:
        acc = ImageChops.lighter(acc, b)
    return acc


def _build_visual_diff_strip(
    canvas_a: Any,
    canvas_b: Any,
    changed_mask: Any,
) -> Any:
    """Render side-by-side `[A | B | DIFF]` visual comparison strip with red highlight overlay."""
    Image, _chops, ImageDraw, _flt, ImageFont, _math, _ops = _import_pillow()
    disp_a = _composite_for_visual_display(canvas_a)
    disp_b = _composite_for_visual_display(canvas_b)
    w, h = disp_a.size
    header_h = 22
    gap = 6
    strip_w = w * 3 + gap * 2
    strip_h = h + header_h

    if strip_w * strip_h > MAX_IMAGE_PIXELS:
        scale = math.sqrt(MAX_IMAGE_PIXELS / float(strip_w * strip_h)) * 0.95
        nw = max(1, min(w, int(w * scale)))
        nh = max(1, min(h, int(h * scale)))
        # Handle extreme aspect ratios where header_h or gap still pushes area over MAX_IMAGE_PIXELS.
        while (nw * 3 + gap * 2) * (nh + header_h) > MAX_IMAGE_PIXELS:
            if nw >= nh and nw > 1:
                nw = max(1, nw // 2)
            elif nh > 1:
                nh = max(1, nh // 2)
            else:
                raise ImageOpsError(
                    "IMAGE_TOO_LARGE",
                    f"visual diff strip exceeds pixel limit {MAX_IMAGE_PIXELS}",
                )
        disp_a = disp_a.resize((nw, nh), Image.Resampling.BILINEAR)
        disp_b = disp_b.resize((nw, nh), Image.Resampling.BILINEAR)
        changed_mask = changed_mask.resize((nw, nh), Image.Resampling.NEAREST)
        w, h = nw, nh
        strip_w = w * 3 + gap * 2
        strip_h = h + header_h

    # Dimmed B + bright red highlight where changed_mask > 0.
    dim_b = Image.blend(disp_b, Image.new("RGB", (w, h), (24, 24, 28)), 0.35)
    red_layer = Image.new("RGB", (w, h), (255, 45, 45))
    diff_panel = Image.composite(red_layer, dim_b, changed_mask)

    strip = Image.new("RGB", (strip_w, strip_h), (32, 34, 38))
    strip.paste(disp_a, (0, header_h))
    strip.paste(disp_b, (w + gap, header_h))
    strip.paste(diff_panel, (2 * (w + gap), header_h))

    draw = ImageDraw.Draw(strip)
    font = ImageFont.load_default()
    draw.text((6, 5), "A (before)", fill=(235, 235, 235), font=font)
    draw.text((w + gap + 6, 5), "B (after)", fill=(235, 235, 235), font=font)
    draw.text((2 * (w + gap) + 6, 5), "DIFF (red = changed)", fill=(255, 110, 110), font=font)
    return strip


def _compute_diff_pair(
    Image: Any,
    ImageChops: Any,
    ImageStat: Any,
    img_a: Any,
    img_b: Any,
    *,
    align: str,
    has_alpha: bool,
) -> dict[str, Any]:
    wa, ha = img_a.size
    wb, hb = img_b.size
    dimensions_match = (wa == wb) and (ha == hb)
    cmp_mode = "RGBA" if has_alpha else "RGB"
    num_channels = 4 if has_alpha else 3

    if dimensions_match or align == "resize":
        comp_a = img_a
        comp_b = img_b if dimensions_match else img_b.resize((wa, ha), Image.Resampling.BICUBIC)
        cw, ch = wa, ha
        union_pixels = wa * ha
        canvas_pixels = wa * ha
        diff_img = ImageChops.difference(comp_a, comp_b)
        max_band = _max_channel_band(diff_img, ImageChops)
    else:
        cw, ch = max(wa, wb), max(ha, hb)
        if cw * ch > MAX_IMAGE_PIXELS:
            raise ImageOpsError(
                "IMAGE_TOO_LARGE",
                f"aligned comparison canvas {cw}x{ch} exceeds pixel limit {MAX_IMAGE_PIXELS}",
            )
        ow, oh = min(wa, wb), min(ha, hb)
        union_pixels = wa * ha + wb * hb - ow * oh
        canvas_pixels = cw * ch
        pad_color: tuple[int, ...] = (235, 235, 235, 0) if has_alpha else (235, 235, 235)
        comp_a = Image.new(cmp_mode, (cw, ch), pad_color)
        comp_a.paste(img_a, (0, 0))
        comp_b = Image.new(cmp_mode, (cw, ch), pad_color)
        comp_b.paste(img_b, (0, 0))
        # Initialize neither-A-nor-B empty canvas space to 0 so it is NEVER scored or painted red.
        zero_px: tuple[int, ...] = (0, 0, 0, 0) if has_alpha else (0, 0, 0)
        full_px: tuple[int, ...] = (255, 255, 255, 255) if has_alpha else (255, 255, 255)
        diff_img = Image.new(cmp_mode, (cw, ch), zero_px)
        diff_img.paste(full_px, (0, 0, wa, ha))
        diff_img.paste(full_px, (0, 0, wb, hb))
        max_band = Image.new("L", (cw, ch), 0)
        max_band.paste(255, (0, 0, wa, ha))
        max_band.paste(255, (0, 0, wb, hb))
        overlap_diff = ImageChops.difference(img_a.crop((0, 0, ow, oh)), img_b.crop((0, 0, ow, oh)))
        overlap_max = _max_channel_band(overlap_diff, ImageChops)
        diff_img.paste(overlap_diff, (0, 0))
        max_band.paste(overlap_max, (0, 0))

    max_diff = max(hi for _lo, hi in diff_img.getextrema())
    mean_abs_diff = sum(ImageStat.Stat(diff_img).sum) / float(union_pixels * num_channels)
    return {
        "comp_a": comp_a,
        "comp_b": comp_b,
        "cw": cw,
        "ch": ch,
        "dimensions_match": dimensions_match,
        "union_pixels": union_pixels,
        "canvas_pixels": canvas_pixels,
        "max_band": max_band,
        "max_diff": max_diff,
        "mean_abs_diff": mean_abs_diff,
    }


def _parse_image_diff_args(
    arguments: Mapping[str, Any], allowed_dirs: Sequence[tuple[Path, Path] | Path] | None
) -> dict[str, Any]:
    path_a = _validate_path(
        arguments.get("image_a"), "image_a", allowed_dirs=allowed_dirs, must_exist=True
    )
    path_b = _validate_path(
        arguments.get("image_b"), "image_b", allowed_dirs=allowed_dirs, must_exist=True
    )
    try:
        overwrite = parse_bool(
            arguments.get("overwrite"), default=False, strict=True, field_name="overwrite"
        )
    except ValueError as exc:
        raise ImageOpsError("INVALID_ARGUMENT", str(exc)) from exc
    pixel_threshold = _parse_int(
        arguments.get("pixel_threshold"), "pixel_threshold", default=8, min_value=0, max_value=255
    )
    align_raw = arguments.get("align") if arguments.get("align") is not None else "pad"
    if not isinstance(align_raw, str) or align_raw.strip().lower() not in ("pad", "resize"):
        raise ImageOpsError(
            "INVALID_ARGUMENT",
            f"parameter 'align' must be 'pad' or 'resize' (got {align_raw!r})",
        )
    output_path: Path | None = None
    if arguments.get("output_path") is not None:
        output_path = _resolve_and_validate_output_path(
            arguments.get("output_path"),
            default_input=None,
            default_suffix="",
            allowed_dirs=allowed_dirs,
            input_paths=[path_a, path_b],
            overwrite=overwrite,
        )
    return {
        "path_a": path_a,
        "path_b": path_b,
        "overwrite": overwrite,
        "pixel_threshold": pixel_threshold,
        "align": align_raw.strip().lower(),
        "output_path": output_path,
    }


def run_image_diff(
    arguments: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    caller: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    allowed_dirs = _parse_allowed_dirs(env, caller=caller)
    opts = _parse_image_diff_args(arguments, allowed_dirs)
    Image, ImageChops, _draw, _flt, _font, _math, _ops = _import_pillow()
    from PIL import ImageStat  # ty: ignore[import-not-found]

    raw_a = _open_image_safe(opts["path_a"])
    raw_b = _open_image_safe(opts["path_b"])
    has_alpha = _has_transparency(raw_a) or _has_transparency(raw_b)
    cmp_mode = "RGBA" if has_alpha else "RGB"
    img_a = _normalize_mode_for_processing(raw_a, preserve_alpha=has_alpha).convert(cmp_mode)
    img_b = _normalize_mode_for_processing(raw_b, preserve_alpha=has_alpha).convert(cmp_mode)
    wa, ha = img_a.size
    wb, hb = img_b.size

    diff = _compute_diff_pair(
        Image, ImageChops, ImageStat, img_a, img_b, align=opts["align"], has_alpha=has_alpha
    )
    pixel_threshold = opts["pixel_threshold"]
    hist = diff["max_band"].histogram()
    changed_pixels = sum(hist[pixel_threshold + 1 :]) if pixel_threshold < 255 else 0
    union_pixels = diff["union_pixels"]
    changed_pixel_pct = (changed_pixels / float(union_pixels) * 100.0) if union_pixels > 0 else 0.0
    changed_mask = diff["max_band"].point(lambda v: 255 if v > pixel_threshold else 0, mode="L")
    diff_bbox = changed_mask.getbbox()
    identical = bool(diff["dimensions_match"] and diff["max_diff"] == 0)

    res: dict[str, Any] = {
        "ok": True,
        "tool": "image_diff",
        "image_a": str(opts["path_a"]),
        "image_b": str(opts["path_b"]),
        "size_a": [wa, ha],
        "size_b": [wb, hb],
        "dimensions_match": diff["dimensions_match"],
        "alpha_compared": has_alpha,
        "align": opts["align"],
        "compared_size": [diff["cw"], diff["ch"]],
        "pixel_threshold": pixel_threshold,
        "changed_pixels": int(changed_pixels),
        "total_pixels": int(union_pixels),
        "union_pixels": int(union_pixels),
        "canvas_pixels": int(diff["canvas_pixels"]),
        "changed_pixel_pct": round(changed_pixel_pct, 4),
        "mean_abs_diff": round(diff["mean_abs_diff"], 4),
        "max_diff": int(diff["max_diff"]),
        "identical": identical,
        "diff_bbox": list(diff_bbox) if diff_bbox is not None else None,
    }
    output_path = opts["output_path"]
    if output_path is not None:
        strip = _build_visual_diff_strip(diff["comp_a"], diff["comp_b"], changed_mask)
        bytes_written = _atomic_save_image(
            strip,
            output_path,
            allowed_dirs=allowed_dirs,
            overwrite=opts["overwrite"],
        )
        res["output_path"] = str(output_path)
        res["output_size"] = [strip.width, strip.height]
        res["bytes_written"] = bytes_written
    return res


# ---------------------------------------------------------------------------
# ToolGatewayServer `--describe` & dispatcher
# ---------------------------------------------------------------------------


def describe_tools() -> dict[str, Any]:
    """Return ToolGatewayServer `--describe` tool manifest."""
    return {
        "tools": [
            {
                "name": "image_cutout",
                "action": "image_cutout",
                "description": (
                    "Remove background locally using ONNX rembg (zero API key; downloads weights on first run "
                    "unless pre-cached or PULSAR_REMBG_OFFLINE=1). Outputs a transparent PNG/WebP or solid "
                    "background color ('white', '#RRGGBB'), with optional subject auto-crop and margin padding."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "input_path": {"type": "string", "description": "Path to source image"},
                        "output_path": {
                            "type": "string",
                            "description": "Optional output path (defaults to <stem>_cutout.png beside input)",
                        },
                        "background": {
                            "type": "string",
                            "default": "transparent",
                            "description": "'transparent', 'white', 'black', or hex color '#RRGGBB'",
                        },
                        "model": {
                            "type": "string",
                            "default": "u2net",
                            "description": "Allowlisted rembg ONNX model name (default 'u2net')",
                        },
                        "alpha_matting": {
                            "type": "boolean",
                            "default": False,
                            "description": "Enable rembg alpha matting for finer edges",
                        },
                        "crop_to_subject": {
                            "type": "boolean",
                            "default": False,
                            "description": "Tightly crop to non-transparent subject bounding box",
                        },
                        "padding_pct": {
                            "type": "number",
                            "default": 0.0,
                            "minimum": 0.0,
                            "maximum": 0.5,
                            "description": "Proportional margin padding around subject (0.0..0.5, e.g. 0.05)",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "default": False,
                            "description": "Allow overwriting an existing output_path",
                        },
                    },
                    "required": ["input_path"],
                },
            },
            {
                "name": "image_clean_scan",
                "action": "image_clean_scan",
                "description": (
                    "Deterministic local document/certificate/receipt photo cleanup (zero generative hallucination). "
                    "Removes uneven shadows and lighting gradients via illumination background division without "
                    "altering or blurring printed text."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "input_path": {"type": "string", "description": "Path to source document photo"},
                        "output_path": {
                            "type": "string",
                            "description": "Optional output path (defaults to <stem>_clean.png beside input)",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["color", "grayscale", "bw"],
                            "default": "color",
                            "description": "Output tone mode: 'color', 'grayscale', or 'bw'",
                        },
                        "shadow_strength": {
                            "type": "number",
                            "default": 1.0,
                            "minimum": 0.0,
                            "maximum": 1.0,
                            "description": "Illumination normalization blend strength (0.0..1.0)",
                        },
                        "auto_contrast": {
                            "type": "boolean",
                            "default": True,
                            "description": "Apply gentle percentile contrast normalization after shadow removal",
                        },
                        "deskew": {
                            "type": "boolean",
                            "default": False,
                            "description": "Estimate and correct small document tilt (-10..+10 deg)",
                        },
                        "bw_threshold": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 254,
                            "description": "Optional manual binarization threshold for mode='bw' (defaults to Otsu)",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "default": False,
                            "description": "Allow overwriting an existing output_path",
                        },
                    },
                    "required": ["input_path"],
                },
            },
            {
                "name": "image_grid_crop",
                "action": "image_grid_crop",
                "description": (
                    "Pure-Pillow visual inspection helper: overlay a labeled coordinate grid (action='grid', "
                    "e.g. A1/B2 or pixel ticks) or zoom/crop a normalized, pixel, or cell region (action='crop', "
                    "optional upscale up to 4x)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["grid", "crop"],
                            "description": "'grid' to draw coordinate overlay, 'crop' to crop/zoom a region",
                        },
                        "input_path": {"type": "string", "description": "Path to source image"},
                        "output_path": {
                            "type": "string",
                            "description": "Optional output path (defaults to <stem>_grid.png or <stem>_crop.png)",
                        },
                        "cols": {
                            "type": "integer",
                            "default": 6,
                            "minimum": 1,
                            "maximum": 26,
                            "description": "Number of grid columns (1..26)",
                        },
                        "rows": {
                            "type": "integer",
                            "default": 6,
                            "minimum": 1,
                            "maximum": 26,
                            "description": "Number of grid rows (1..26)",
                        },
                        "label_style": {
                            "type": "string",
                            "enum": ["alphanumeric", "pixels", "both"],
                            "default": "alphanumeric",
                            "description": "Grid label style for action='grid'",
                        },
                        "line_color": {
                            "type": "string",
                            "default": "#FF3B30",
                            "description": "Grid line color ('#RRGGBB' or named color)",
                        },
                        "line_opacity": {
                            "type": "number",
                            "default": 0.45,
                            "minimum": 0.05,
                            "maximum": 1.0,
                            "description": "Grid line opacity (0.05..1.0)",
                        },
                        "norm_box": {
                            "type": "array",
                            "items": {"type": "number"},
                            "minItems": 4,
                            "maxItems": 4,
                            "description": "Normalized crop box [x0, y0, x1, y1] in 0..1 for action='crop'",
                        },
                        "pixel_box": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "minItems": 4,
                            "maxItems": 4,
                            "description": "Pixel crop box [x, y, w, h] for action='crop'",
                        },
                        "x": {"type": "integer", "minimum": 0, "description": "Pixel crop left x"},
                        "y": {"type": "integer", "minimum": 0, "description": "Pixel crop top y"},
                        "w": {"type": "integer", "minimum": 1, "description": "Pixel crop width"},
                        "h": {"type": "integer", "minimum": 1, "description": "Pixel crop height"},
                        "cell": {
                            "type": "string",
                            "description": "Grid cell shorthand e.g. 'B2' (uses cols/rows, default 6x6)",
                        },
                        "upscale": {
                            "type": "number",
                            "default": 1.0,
                            "minimum": 1.0,
                            "maximum": 4.0,
                            "description": "Optional Lanczos upscale factor for action='crop' (1.0..4.0)",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "default": False,
                            "description": "Allow overwriting an existing output_path",
                        },
                    },
                    "required": ["action", "input_path"],
                },
            },
            {
                "name": "image_diff",
                "action": "image_diff",
                "description": (
                    "Deterministic alpha-aware pixel comparison between two images (pure Pillow). Reports "
                    "dimension match, changed_pixel_pct, mean_abs_diff, max_diff, identical flag, and optionally "
                    "writes a side-by-side red diff highlight PNG for visual verification."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "image_a": {"type": "string", "description": "Path to baseline / before image"},
                        "image_b": {"type": "string", "description": "Path to candidate / after image"},
                        "output_path": {
                            "type": "string",
                            "description": "Optional path to write side-by-side [A | B | DIFF] PNG",
                        },
                        "pixel_threshold": {
                            "type": "integer",
                            "default": 8,
                            "minimum": 0,
                            "maximum": 255,
                            "description": "Per-pixel max channel delta threshold to count as changed (0..255)",
                        },
                        "align": {
                            "type": "string",
                            "enum": ["pad", "resize"],
                            "default": "pad",
                            "description": "How to align differing dimensions ('pad' union canvas or 'resize' B to A)",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "default": False,
                            "description": "Allow overwriting an existing output_path",
                        },
                    },
                    "required": ["image_a", "image_b"],
                },
            },
        ]
    }


_ACTION_DISPATCH: dict[str, Callable[..., dict[str, Any]]] = {
    "image_cutout": run_image_cutout,
    "cutout": run_image_cutout,
    "image_clean_scan": run_image_clean_scan,
    "clean_scan": run_image_clean_scan,
    "image_grid_crop": run_image_grid_crop,
    "grid_crop": run_image_grid_crop,
    "image_diff": run_image_diff,
    "diff": run_image_diff,
}


def invoke_action(
    *,
    action: str,
    arguments: Mapping[str, Any] | None = None,
    caller: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    act = str(action or "").strip()
    if act.startswith("mcp__"):
        act = act.rsplit("__", 1)[-1].strip()
    handler = _ACTION_DISPATCH.get(act)
    if handler is None:
        return {
            "ok": False,
            "code": "UNKNOWN_ACTION",
            "error": f"unknown action: {action!r}",
        }
    args_map = arguments if isinstance(arguments, Mapping) else {}
    try:
        return handler(args_map, env=env, caller=caller)
    except ImageOpsError as exc:
        return exc.to_payload()
    except Exception as exc:
        return {
            "ok": False,
            "code": "INTERNAL_ERROR",
            "error": f"{type(exc).__name__}: {exc}",
        }


def main(argv: list[str] | None = None) -> int:
    reconfigure_utf8_stdio(include_stdin=True)
    real_stdout = sys.stdout
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    parser = argparse.ArgumentParser(
        prog="python -m adapters.office.image_ops",
        description="Pulsar ToolGatewayServer opt-in local deterministic image utilities",
    )
    parser.add_argument("--describe", action="store_true", help="Print ToolGatewayServer JSON tool manifest")
    parser.add_argument(
        "--invoke",
        action="store_true",
        help="Read one ToolGatewayServer JSON invocation payload from stdin and write JSON result to stdout",
    )
    try:
        parsed_args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    if parsed_args.describe:
        print(json.dumps(describe_tools(), ensure_ascii=False), file=real_stdout)
        return 0

    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "code": "INVALID_JSON", "error": f"failed to parse stdin JSON: {exc}"},
                ensure_ascii=False,
            ),
            file=real_stdout,
        )
        return 2

    if not isinstance(payload, dict):
        print(
            json.dumps(
                {"ok": False, "code": "INVALID_JSON", "error": "stdin payload must be a JSON object"},
                ensure_ascii=False,
            ),
            file=real_stdout,
        )
        return 2

    action = str(payload.get("action") or payload.get("tool") or "").strip()
    raw_args = payload.get("arguments")
    if raw_args is not None and not isinstance(raw_args, dict):
        print(
            json.dumps(
                {"ok": False, "code": "INVALID_ARGUMENT", "error": "'arguments' must be a JSON object"},
                ensure_ascii=False,
            ),
            file=real_stdout,
        )
        return 2
    raw_caller = payload.get("caller")
    caller = raw_caller if isinstance(raw_caller, dict) else {}

    # Isolate protocol stdout from any third-party library prints (rembg / onnxruntime / cv2).
    with contextlib.redirect_stdout(sys.stderr):
        result = invoke_action(action=action, arguments=raw_args or {}, caller=caller)
    print(json.dumps(result, ensure_ascii=False), file=real_stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
