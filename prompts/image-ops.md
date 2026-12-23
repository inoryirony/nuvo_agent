# Image Ops (Optional Local Deterministic Utilities)

> Strictly opt-in (`adapters.office.image_ops`), disabled by default, zero API keys, no external LLM/vision calls.

## Capabilities & Boundaries

Deterministic local pixel/mask ops only:
1. `image_cutout` — CPU ONNX background removal (`rembg`) -> transparent PNG/WebP or solid color (`"white"`, `"#RRGGBB"`), optional `crop_to_subject=true`, `padding_pct`. Downloads allowlisted `.onnx` on first run unless pre-cached in `PULSAR_REMBG_MODEL_DIR` / `U2NET_HOME` or locked with `PULSAR_REMBG_OFFLINE=1` (fails closed with `MODEL_NOT_CACHED`).
2. `image_clean_scan` — Document/receipt/whiteboard shadow removal via background division (`cv2`, pure `Pillow` fallback). Composites alpha onto white; `mode="color" | "grayscale" | "bw"`, optional `deskew=true`.
3. `image_grid_crop` — Pure `Pillow`: labeled grid (`action="grid"`, e.g. `A1`/`B2` or px ticks) or zoom crop (`action="crop"`, `norm_box`, `pixel_box`, `x/y/w/h`, `cell`, Lanczos `upscale` `1.0..4.0`).
4. `image_diff` — Pure `Pillow` alpha-aware diff (`pad` or `resize`): returns `changed_pixel_pct`, `mean_abs_diff`, `max_diff`, `identical`, optional `[A | B | DIFF]` red highlight PNG.

Does NOT: generative redraw/inpainting/style transfer, OCR/vision understanding (inspect outputs with vision input instead), or overwrite inputs unless `overwrite=true`.

## Patterns

- **Dense drawings/screenshots**: `image_grid_crop(action="grid", input_path=..., cols=6, rows=6)` -> identify cell (e.g. `C4`) -> `image_grid_crop(action="crop", input_path=..., cell="C4", upscale=2.5)` (or `norm_box=[x0, y0, x1, y1]`).
- **Shadowed photos**: `image_clean_scan(input_path=..., mode="color")` (or `"grayscale"`/`"bw"`), optional `deskew=true`.
- **Cutout**: `image_cutout(input_path=..., background="white", crop_to_subject=true, padding_pct=0.05)`. On `DEPENDENCY_MISSING` or `MODEL_NOT_CACHED`, report the hint; do not retry-loop.
- **Verify edits**: `image_diff(image_a=before_path, image_b=after_path, output_path=diff_path)`.

## Opt-in `tool-gateway.json`

```json
{
  "services": {
    "image_ops": {
      "kind": "exec",
      "lock": "image_ops",
      "command": ["python", "-X", "utf8", "D:/work/nuvo_agent/adapters/office/image_ops.py"],
      "cwd": "D:/work/nuvo_agent",
      "discover": true,
      "timeout_sec": 60,
      "env": {
        "PULSAR_IMAGE_ALLOWED_DIRS": "/path/to/aide-state/lanes;/path/to/aide-state/inbox",
        "PULSAR_REMBG_MODEL_DIR": "/path/to/aide-state/models/rembg",
        "PULSAR_REMBG_OFFLINE": "1"
      }
    }
  }
}
```

## Security & Dependencies

- **Fail-closed allowlist**: denied (`CONFIG_ERROR`) unless `PULSAR_IMAGE_ALLOWED_DIRS` (`;` Win, `;`/`:` POSIX) or gateway `caller.lane_dir`/`caller.inbox_dir` is set. Empty `PULSAR_IMAGE_ALLOWED_DIRS=""` always fails closed. CLI-only opt-out: `PULSAR_IMAGE_ALLOW_UNRESTRICTED=1`.
- **Path & input guards**: blocks POSIX symlinks (`O_NOFOLLOW` + `lstat`) and Windows reparse points (except OneDrive placeholders `(tag & 0xFFFF0FFF) == 0x9000001A`), bad extensions, bombs (`> 50MP` / `> 50MiB`), out-of-range params, overwrites (atomic writes).
- **Models**: `image_cutout` enforces built-in allowlist (override via `PULSAR_REMBG_ALLOWED_MODELS`); `PULSAR_REMBG_OFFLINE=1` blocks downloads.
- **Deps**: required `pillow`; optional `rembg[cpu]` (`image_cutout`), `opencv-python-headless numpy` (faster `image_clean_scan`).
