# Layout-Preserving Document Normalization & Translation

When translating or converting Office/PDF documents, **preserve the original file structure and layout** (tables, merged cells, borders, images, headers/footers, styles, and Excel formulas). Never flatten a `.docx`, `.xlsx`, `.pptx`, or `.pdf` into plain text and rebuild it from scratch.

## 1. Choose the Right Tool by Input Format

| Input Format | Workflow |
|---|---|
| Legacy Office (`.doc`, `.xls`, `.ppt`, `.rtf`, `.odt`, `.ods`, `.odp`) | 1. Call `doc_normalize` to convert to canonical `.docx` / `.xlsx` / `.pptx` (auto-inferred if `target_format` is omitted).<br>2. Translate the normalized file with `doc_translate_ooxml`. |
| Modern Office (`.docx`, `.xlsx`, `.pptx`) | Call `doc_translate_ooxml` directly. |
| PDF (`.pdf`) | Call `doc_translate_pdf` (`mode="mono"` for monolingual, `mode="dual"` for side-by-side bilingual). |

## 2. OOXML Translation Modes (`doc_translate_ooxml`)

### Preferred Zero-Key 2-Step Flow (Works Without External API Keys)
1. **Extract**: Call `doc_translate_ooxml(action="extract", input_path=...)` to obtain deterministic segment IDs (`seg_0001`, ...), locations, and source text.
2. **Translate in-session**: Translate each segment accurately while preserving numbers, units, SKUs, codes, dates, URLs, and terminology consistency. Keep segment IDs exact.
3. **Apply**: Call `doc_translate_ooxml(action="apply", input_path=..., output_path=..., translations={...}, verify_layout=true)`.

### Optional 1-Shot Flow (Requires Configured API Key)
- Call `doc_translate_ooxml(action="translate", input_path=..., output_path=..., target_lang=..., glossary={...}, verify_layout=true)`.
- Requires `PULSAR_TRANSLATE_API_KEY` (or `OPENAI_API_KEY`). If the tool returns `code="CONFIG_MISSING"`, immediately fall back to the 2-step `extract` → `apply` flow above.

## 3. Layout Overflow & Font Scaling

- Pass `verify_layout=true` on `apply` or `translate` whenever page fidelity matters. When LibreOffice is available, it compares source vs. output PDF page counts and reports `source_pages`, `output_pages`, and `page_overflow`.
- If `page_overflow=true` (common when translating concise languages like Chinese/English into verbose scripts like Thai, German, or French), re-apply with `font_scale` (e.g. `0.85` or `0.8`) and `overwrite=true` on the output file, then re-verify.

## 4. Safety, Deployment & Error Handling

- **Never overwrite source files by default**: always write to a distinct `output_path` (e.g. `<stem>_<lang><ext>`). Only pass `overwrite=true` when updating your own generated output or explicitly asked.
- **Excel formulas**: `doc_translate_ooxml` automatically skips formula cells (`<f>`) and numeric cells — do not manually rewrite formulas.
- **Missing dependencies**: if `doc_normalize` or `doc_translate_pdf` returns `code="DEPENDENCY_MISSING"`, report the exact missing CLI (`soffice` or `babeldoc`/`pdf2zh`) and install guidance clearly instead of fabricating converted output.
- **Path boundaries**: if `PULSAR_DOC_ALLOWED_DIRS` is enforced and returns `code="PATH_NOT_ALLOWED"` or `code="CONFIG_ERROR"`, move/stage files inside an allowed directory rather than bypassing path checks.
- **Gateway timeout recommendation**: when configuring the `doc_translate` exec service in `tool_gateway.json`, set `"timeout_sec": 360` (or higher) so large LibreOffice conversions and multi-page PDF translations do not time out prematurely.
