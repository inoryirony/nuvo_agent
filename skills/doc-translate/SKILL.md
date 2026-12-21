---
name: doc-translate
description: 需要保留原版式翻译 Word/Excel/PPT/PDF（如泰文/英文工艺卡、BOM、操作说明、检验单）或把老旧 .doc/.xls/.ppt 转为标准新版 Office/PDF 时加载本 skill。严禁用纯文本重排替代原版式文档，也严禁用 bash 手写循环硬调字号。
---

# doc-translate — 原版式文档翻译与老格式转换

优先使用网关工具 `mcp__doc_translate__doc_normalize`、`mcp__doc_translate__doc_translate_ooxml`、`mcp__doc_translate__doc_translate_pdf`，不要自己写脚本拆解或重排成纯文本。

## 1. 先问清口径（若用户未明说）
- 如果用户没说要「原版式」还是「纯文字译稿」，默认**保持原版式**；只有明确要求重排摘要时才出纯文字稿。
- 路径约束：输入和输出文件都必须在允许目录内（如 `D:/work/erp-pilot/exports`、`D:/work/erp-pilot/robot-inbox`、`D:/work/sksoft-erp/exports` 等），**严禁把输出写到系统 Temp 或 `work/` 目录**。

## 2. 按文件类型选工具
1. **老格式 `.doc` / `.xls` / `.ppt`**：
   - 先调用 `mcp__doc_translate__doc_normalize` 转为 `.docx` / `.xlsx` / `.pptx`（或 `.pdf`），再翻译。
2. **新版 Office（`.docx` / `.xlsx` / `.pptx`）**：
   - 默认调用 `mcp__doc_translate__doc_translate_ooxml(action="translate", input_path=..., output_path=..., target_lang=...)`（已直连 DeepSeek，自动原位替换并保留表格/图片/页眉页脚/签章）。
   - 若含大量行业专有名词需先统一术语表，可走两步：`action="extract"` 导出文本段 → 翻译并校对术语 → `action="apply"` 回写。
   - 若译文变长导致串页（尤其是中译泰、中译英），调小 `font_scale`（如 `0.85`–`0.92`）重跑一次。
3. **PDF（`.pdf`）**：
   - 直接调用 `mcp__doc_translate__doc_translate_pdf(input_path=..., output_path=..., target_lang=...)`（底层走 BabelDOC + DeepSeek，自动返回 `page_parity` 页数校验）。
   - 如果原 PDF 是纯扫描图片（无文字层），工具会如实提示，需先说明扫描件限制，不假装完成。

## 3. 交付前视觉验收
- 翻译完成后，将输出文件转/读为 PDF，用 `pymupdf` 渲染首页及含表/含图关键页为 PNG，调用 `read` 肉眼确认：**无乱码、无漏译整段、无文字叠压框线、页数与原版一致或说明原因**，再通过 `deliver_file` 发给对方。
