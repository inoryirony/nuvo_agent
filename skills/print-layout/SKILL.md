---
name: print-layout
description: 准备并提交任何打印任务（图片/发票/截图、Excel/Word、单据/通知/报表、或现成 PDF）时加载本 skill：先把非 PDF 素材按 A4 规范排版为 PDF，再用 PyMuPDF 渲染成 PNG 并调用 read 视觉自检（无乱码、无截断、无重叠、无孤儿尾页、方向正确），最后查打印机状态并调用 print_file 提交。
---

# print-layout — 先排版、看图验收、再打印

`print_file` 只接受排版好的 `.pdf`，**严禁盲打**。每次打印都必须走完「**生成/检查 PDF → 渲染 PNG 用 `read` 肉眼看图 → 查打印机并提交**」三步闭环。

## 1. 按素材类型生成干净的 A4 PDF

生成物**必须**落到当前会话允许目录（`$LANE_EXPORTS` / 同会话 `artifacts`/`tmp` 目录；owner 本机可用 `DWS_ERP_EXPORT_DIR` 或 `D:/work/sksoft-erp/exports`），**严禁写到 `C:\Users\...\AppData\Local\Temp` 等系统临时目录**（会被 `print_file` 路径白名单拦截）；无本地 shell 时优先用 `lane_python` 处理素材、`mcp__office__html_to_pdf` 渲染 HTML→PDF、`mcp__office__doc_render_preview` 渲染 PNG 预览图，直接用 `python` / `msedge` / `soffice`，**不写解释器绝对路径、不 `pip install`、不改系统环境**。

- **图片 / 手机拍发票 / 截图（PNG / JPG / WEBP）**
  1. 无本地 shell 时，可直接调用 `mcp__office__html_to_pdf` 并在 HTML 中使用 `<img src="lane-file://inbox/xxx.jpg">`（或直接传 `inline_images=["inbox/xxx.jpg"]` 按标准 A4 竖版上半页模板直出 PDF）：服务端会自动校验 `lane_dir/{inbox,exports,artifacts}` 边界、拒绝外链/`<script>`/`..` 穿越与 SVG，并自动调用 `PIL.ImageOps.exif_transpose` 纠偏方向后 base64 内联，严禁手写 `file://` 或 `http(s)://` 外链。
  2. 有本地 Python/Edge 时，先用 `PIL.ImageOps.exif_transpose(img)` 纠正手机 EXIF 旋转，避免打出来倒置或横躺；手机拍发票/电子发票图片默认嵌入 A4 竖版上半页 HTML（`@page { size: A4 portrait; margin: 6mm; }`，图片等比限制 `max-width: 100%; max-height: 136mm;` 居中置顶、下半页留白方便裁切），打印时传 `print_settings="portrait,noscale"`；普通宽图/截图再按需改 `landscape` 或等比居中，多张小票/电子发票仅在用户明确要求时做 2-up 拼页。用 Edge 无头渲染为 PDF：
     ```bash
     "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe" --headless=new --disable-gpu --no-pdf-header-footer --print-to-pdf="<out.pdf>" "<html_file_uri>"
     ```
- **通知 / 检验单 / 对账表 / 图表报告**
  - 优先写自包含 HTML + CSS `@page` + `font-family: "Microsoft YaHei", sans-serif`（表格加 `border-collapse: collapse`，行块加 `break-inside: avoid`），无本地 shell 时直接调用 `mcp__office__html_to_pdf`，有本地浏览器时走上面 `msedge --print-to-pdf`。
  - 避免用未注册中文字体的 `reportlab` 直接画中文（容易打出一页黑方块）。
- **现成 `.docx` / `.xlsx` 原样打印**
  - `.docx`：可用 `soffice --headless --convert-to pdf --outdir "<dir>" "<file>"`。
  - `.xlsx`：直接转 PDF 极易把宽表硬拆成多页零碎纸。转换前先用 `openpyxl` 调整页面设置（按列宽设 `orientation = "landscape"`、`fitToWidth = 1`、`fitToHeight = 0`、`sheet_properties.pageSetUpPr.fitToPage = True`），再转 PDF；或提取有效表数据用 HTML 表格重排。
- **对方发来的现成 `.pdf`**
  - 无需重新排版，直接进入第 2 步查页数与看图确认（防止误把几十页大文件整本打出，或页面严重异常）。
  - **电子发票 PDF（标准 `210×140mm` / A5 横向）例外提示**：`print_file` 会自动将其正向等比放入 A4 竖版上半页（四周留白 `6mm`）并改写为 `portrait,noscale`，严禁再用 `fit` 或旋转 90° 铺满整张 A4。

## 2. 打印前强制视觉自检（渲染 PNG + `read` 看图）

调用 `print_file` **之前**，无本地 shell 时优先调用 `mcp__office__doc_render_preview(input_path=pdf_path)` 生成预览图；有本地 Python 时也可用 `pymupdf`（`import pymupdf`）检查页数并渲染 PNG，再调用 `read` 工具**实际查看图片**：

```python
import pymupdf
doc = pymupdf.open(pdf_path)
print("pages:", len(doc), "size:", doc[0].rect)
# <=4 页全部渲染；>4 页至少渲染第 1 页、第 2 页和最后 1 页
pages_to_check = list(range(len(doc))) if len(doc) <= 4 else [0, 1, len(doc) - 1]
for idx in pages_to_check:
    doc[idx].get_pixmap(dpi=130).save(f"{preview_dir}/page_{idx+1}.png")
```

用 `read` 逐张检查以下 **5 项**，任一项不通过就**先改版再重看，严禁带着瑕疵硬打**：
1. **文字与符号**：中文、数字、符号清晰无乱码、无黑方块；
2. **表格与边界**：列宽完整不被裁断、边框清晰、数字对齐；
3. **图文关系**：无文字与图片/标题重叠遮挡，照片方向正确未倒置；
4. **分页合理**：没有多余空白页，也没有“最后一页只孤零零掉出 1–2 行”的孤儿尾页（出现时微调边距/字号/行距压回整页）；
5. **页数风险**：若总页数 **超过 5 页**且用户未明确说“全部打印”，先告知总页数请用户确认范围后再打。

## 3. 查设备 → 提交打印 → 核对回执

1. **先调 `printers`**：查看所有可用打印机的真实 WMI 状态（`printer_status`、`printer_state`、端口、黑白/彩机）。
   - 彩色图表/红章/彩色单据优先选彩机，普通黑白文字/表单优先选黑白机；若用户已指定打印机则按指定执行。
   - 目标机为 `Offline` / `Error` / `Paused` 等异常状态时，**不要强塞队列**，如实告知原始状态并给出其他在线机供选择。
2. **再调 `print_file`**：
   - `print_settings` 默认用 `"fit"` 防止裁边；按需组合 `"1-3,fit"`、`"duplex"`、`"monochrome"`、`"landscape"`；需要严格 1:1 原尺寸（如标贴/条码尺）时用 `"noscale"`。
   - 失败时直接根据工具返回的原始 JSON 字段（`error`、`exit_code`、`stdout`、`stderr`、`printer_status`）定位原因并如实告知，不编造理由。
3. **复查与回复**：
   - 提交成功后可按需调 `print_status(job_id=..., printer=...)` 复查状态；
   - 回复写明：**打印机名称、总页数、任务号（`job_id`）、当前队列状态**，不承诺物理已出纸；
   - 若经过重新排版/拼页且方便对方核对留底，可顺手用 `deliver_file` 把这份最终 PDF 发给对方。

## 8. 罗孚财务凭证半页（A5）缩打与本机打印机口径

- **财务报销 / 钉钉审批凭证与电子发票（半张 A4 规范）**：
  - 凡财务报销单、付款审批单、钉钉审批打印凭证，内容总高度控制在**半张 A4 以内**（推荐 `@page { size: 210mm 148mm; margin: 8mm 10mm; }` 即 A5 横向，或在 A4 纵向页上半区 `max-height: 138mm` 紧排、下半页留白便于裁切贴凭证）。
  - 电子发票 PDF（`210×140mm` / A5 横向）及报销/付款附件发票一律正向排在 A4 竖版上半页并使用 `portrait,noscale`（`print_file` 已自动兜底规范化），严禁按“附件排 A4”旋转 90° 或用 `fit` 放大铺满整张 A4；拍照/图片发票先嵌入 A4 竖版上半页 HTML（`max-height: 136mm`）转 PDF 后再以 `portrait,noscale` 打印。
  - 字号可紧凑至 `8.5pt–9.5pt`、行距 `1.25`，保留单号、事由、金额大小写、附件/发票摘要、完整审批节点与时间，视觉自检确认单页完结、金额数字清晰无裁切；打印时传 `print_settings="noscale"`（若走 A4 上半页）或 `"fit"`（若打印机仅装 A4 纸盒时优先用 A4 上半页布局 + `noscale` 确保物理尺寸严格 ≤ 半张 A4！）。
- **QA 成品检验单打印**：
  - 页眉：居中 `杭州罗孚音响有限公司`，右对齐 `NK-QR-16-13`；明细必须保留 `序列号` 栏。
- **本机打印机**：
  - 打印前以 `printers` 工具实时列表为准。默认稳定在线机为 `HPC01803AAD1FF(HP Laser MFP 131 133 135-138)`（二楼办公室 HP 黑白激光）；彩打可选 `NPIAD71CF (HP Color LaserJet MFP M180n)`（在线时）。IQC 彩机 `IQC EPSON L310` 与质量部黑白机 `QA HP P1007` 均已挂载就绪，按人员默认路由自动选择；切勿臆测未出现在 `printers` 列表中的机器名。

## 9. 转发钉钉审批卡片自动套打与自助建模板闭环

- **已注册模板直接套打**：收到 `[审批卡片 procInstId=<id>]`（用户直接从钉钉审批转发卡片，未导出 PDF）时：
  1. 先调用 `mcp__oa_voucher__oa_payment_voucher_render(proc_inst_id="<id>")`；若用户明确要求连同附件/发票/图片/Excel/Word 一起打印，传 `include_attachments=true`（工具自动下载 PDF、把图片转为 A4 PDF（横版置顶上半页）、把 Excel/Word（`.xlsx/.xls/.docx/.doc`）转为 A4 横向 PDF，全部汇总在 `printable_files`、`printable_items` 及 `total_printable_pages` 中；仅 `.zip` 等压缩包或不可打印格式标记为 `skipped_unsupported`，需如实告知用户）；
  2. 工具会强制校验私聊 + 模板白名单 + 审批参与者权限，并按审批模板自动路由生成 A4 竖版正式凭证 `pdf_path` 与 `preview_png_path`（底栏印实时反查的电子审批文字记录，不含电子手写签名图与免责脚注）；未传 `include_attachments=true` 时也会返回 `attachments` 清单，打完正文后可顺带告知并询问是否连附件一起打；
  3. 用 `read` 查看 `preview_png_path` 视觉验收无误后，核对 `total_printable_pages`（超过 5 页或未指定机位仍先确认），调 `printers` 查设备再按 `printable_items` 每项各自的 `print_settings_hint` 调用 `print_file`（审批单/发票/图片用 `"portrait,noscale"`，Excel/Word A4 横向 PDF 用 `"landscape,fit"`）。
- 若用户直接上传现成 `.pdf`（例如需保留手写签名原图），**仍然一律原样打印，严禁重画或套模板重排**。
- **新单据自助建模板（三步闭环，严禁自造临时脚本绕过审批）**：
  1. **生成草稿与真机预览**：让对方在私聊里转发一张同流程已通过的审批卡片并提供版式要求，调用 `oa_template_propose(template=..., sample_proc_inst_id=...)` 生成声明式模板草稿和真实 PDF/PNG 预览图；用 `read` 肉眼自检无乱码/裁切/裸数字 UID 后，用 `deliver_file` 把预览发给对方确认。修改现有模板时先调 `oa_template_status(template_id=...)` 获取 `active_template` 完整 JSON 底稿微调；新建审批单模板优先使用 `layout_kind="generic_kv_table"`（无明细表时 `detail_table` 传 `null`）。
  2. **下一轮提交钉钉审批**：仅在对方于**下一条私聊消息**明确回复确认后，调用 `oa_template_submit(template_id=..., draft_sha256=..., note=...)`——系统自动上传预览图并发起钉钉「AI助手权限与操作审批」（走「直属主管审批 → 马总终审」）。
  3. **自动过门禁热生效**：审批通过后后台会自动复核并热生效（也可随时调 `oa_template_status` 即时同步或查看本人草稿/待审进度）；驳回或撤销会保留原草稿供修改重提。
  - **严禁**在会话 `artifacts/` 中编写一次性 `.py` 模板渲染脚本或维护自定义模板 JSON 绕过该审批流。

## 10. 罗孚 / 杭咖 / 迈旭送货单全公司共享单号台账（私聊与群聊强制通用）

- **严禁**再读写各自会话工作区的 `artifacts/送货单_单号台账.json`（已于 2026-12-23 合并迁移至全公司共享 SQLite 原子台账）。
- 开具或打印送货单前，**必须先调用 `delivery_note_reserve`** 原子领号（`company`：`罗孚`/`N` 默认、`杭咖`/`H`、`迈旭`/`M`；明细超 10 行拆多张时传 `count`）；打印完成后调用 **`delivery_note_record`** 补齐供应商/采购单/打印机/摘要（采购部/仓库外部手动用过的单号也用此工具补登防重）。
- 作废或跳号占位调用 **`delivery_note_void`**（必填原因，流水号永不回退）；查当前最大已用号和最近记录调用 **`delivery_note_ledger_status`**。
