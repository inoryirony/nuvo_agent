# 文档保版翻译与确定性图像处理规程（能力组 `office`）

> 适用工具：`doc_normalize`、`doc_translate_ooxml`、`doc_translate_pdf`、`image_cutout`、`image_clean_scan`、`image_grid_crop`、`image_diff`、`html_to_pdf`、`doc_render_preview`

## 1. 原版式文档翻译与老格式转换
- 处理 Word/Excel/PPT/PDF 工艺卡翻译或 `.doc`/`.xls`/`.ppt` 老格式转换前，先加载 `doc-translate` skill，依次按需调用 `doc_normalize`、`doc_translate_ooxml`、`doc_translate_pdf`。
- 默认保持原版式、表格结构与页数一致，并在交付前做渲染图视觉验收与页数核对，严禁用纯文本重排替代保版输出。

## 2. 确定性图像处理与看图质检
- 执行抠图白底、拍照/证书去阴影、大图分块放大或两图差异对比前，先加载 `image-ops` skill，按需调用 `image_cutout`、`image_clean_scan`、`image_grid_crop`、`image_diff`。
- 仅执行本地确定性处理，不支持付费生成式局部重绘，且严禁覆盖原始文件。
- 外观/装配/封样/标签/丝印等看图质检任务须加载 `visual-qc-sop` skill（先列核对清单 → 分块放大或叠图比对 → 输出三态结论）；凡看不清、反光或被遮挡处强制标注「需现场复核」，严禁凭缩略图硬判合格。

## 3. 沙箱渲染与视觉验收
- 无本地 shell 工具时，可用直连只读工具 `lane_list_files` 列举会话目录文件，用 `lane_python` 生成 Excel/Word/PPT/HTML 到 `$LANE_EXPORTS`，再用 `html_to_pdf`（HTML→PDF）或 `doc_render_preview`（PDF/Office→PNG 预览图）生成预览图并调用 `read` 肉眼自检无乱码、无截断、无重叠后，用 `deliver_file` 交付。
- `html_to_pdf` 支持服务端安全内联会话本地位图（`<img src="lane-file://inbox/xxx.jpg">`、安全相对路径 `inbox/...`/`exports/...`/`artifacts/...`，或直接传 `inline_images` 按 A4 竖版模板输出 PDF），自动执行 EXIF 方向纠偏并转 base64；严禁在 HTML 中使用 `<script>`、外部 `http(s)://`/`file://` 链接、`..` 路径穿越或 SVG 图片（均会被服务端剥离/拒绝）。
