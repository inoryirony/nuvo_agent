---
name: office-polish
description: 需要对 Excel/Word/PPT 做深度排版、多页签合并、列宽自适应与冻结首行、条件标红、图片按单元格嵌入、PPT 模板填数或成稿交付时加载本 skill。改完必须渲染转图并肉眼验收后再发给对方。
---

# office-polish — Office 深度排版与视觉验收

宿主机 `python` 已内置 `openpyxl`、`python-docx`、`python-pptx`、`pymupdf`、`PIL`，以及 `D:/tools/LibreOffice/program/soffice.exe`。所有最终交付文件落到会话隔离导出目录（`$LANE_EXPORTS`；无本地 shell 时用 `lane_python` 生成成品）。

## 1. Excel（`openpyxl`）交付基线
- **结构规范**：统一表头加粗+浅底色+居中；冻结首行（`ws.freeze_panes = "A2"`）；开启自动筛选；多页签合并时保留来源列或统一汇总页。
- **列宽与格式**：按中英文字符实际视觉宽度（中文按 2 宽、英文按 1 宽）计算列宽并加 `4` 字符余量，设上限防超宽，避免出现 `###`；金额/数量设千分位格式并右对齐；长备注列开 `wrap_text=True` 并显式估算行高。
- **异常高亮**：缺料、超期、不合格、差异项用浅红底深红字条件标红，不靠纯文字藏在表格中间。
- **图片嵌入**：用 `PIL` 先读尺寸并纠正 EXIF 旋转，按目标单元格宽高比等比缩放，**同步把对应行高与列宽调大至略大于图片尺寸**，防止图片盖住相邻文字。

## 2. Word / PPT（`python-docx` / `python-pptx`）交付基线
- 有公司模板时优先在模板原位替换占位符，保留页眉页脚、字体（中文优先微软雅黑/宋体）和配色。
- PPT 单页控制信息密度，表格/文本框防止文字撑出底框；表格列宽显式分配。

## 3. 交付前强制渲染回看（不盲发）
1. 无本地 shell 时优先调用 `mcp__office__doc_render_preview(input_path=<file>, dpi=150)`（HTML 成稿先调 `mcp__office__html_to_pdf`）一步生成预览 PNG。
2. 有本地工具时也可走 `soffice --headless -env:UserInstallation=file:///D:/work/erp-pilot/tmp/lo_profile --convert-to pdf --outdir <dir> <file>` 再用 `pymupdf` 渲染成 PNG（150 DPI）。
3. 调用 `read` 查看渲染出的 PNG，确认**无乱码、无 `###`、无文字截断、无图片盖字、无多余空白尾页**后，再用 `deliver_file` 发送。
