---
name: image-ops
description: 需要对图片做本地确定性处理——抠图去背景/换白底、拍照/证书/文档去阴影反光与透视纠偏、高分辨率图片分块放大看细节、两张图自动对齐与差异高亮时加载本 skill。严禁手写粗糙 PIL 脚本替代，也不承诺不支持的 AI 生成式修图。
---

# image-ops — 本地确定性图像处理

优先使用网关工具 `mcp__image_ops__image_cutout`、`mcp__image_ops__image_clean_scan`、`mcp__image_ops__image_grid_crop`、`mcp__image_ops__image_diff`。所有工具均为本地免费离线执行，**绝不覆盖原图**，输出必须落到允许目录（如 `D:/work/erp-pilot/exports`）。

## 1. 四个工具怎么选
- **抠图 / 换纯白底**：`mcp__image_ops__image_cutout`
  - 默认 `model="u2net"`（宿主机已离线缓存，严禁随意切未缓存模型）。
  - 要透明 PNG 传 `background="transparent"`；要白底商品图/零件图传 `background="#FFFFFF"`。
- **拍照文档 / 奖状 / 单据去阴影反光**：`mcp__image_ops__image_clean_scan`
  - 用于去光照不均、阴影、泛黄底色，提升文字与印章清晰度。
- **高分辨率大图分块放大查细节**：`mcp__image_ops__image_grid_crop`
  - 手机拍板卡、丝印、位号、标签、外观缺陷时，先切九宫格（如 `rows=3, cols=3`）再逐块用 `read` 放大核对，避免漏看角落。
- **两图差异对比与高亮**：`mcp__image_ops__image_diff`
  - 用于来料与封样比对、两版图纸/丝印找差异，自动输出差异热图与差异区域坐标框。

## 2. 明确能力边界（绝不硬撑）
- 本工具族是**确定性图像算法 + 离线前景抠图**，**不支持指令式 AI 生成/局部重绘**（例如：把围栏样式改掉、抹掉遮挡物并脑补后面背景、无中生有画新物体）。
- 遇到这类生成式修图需求时，**直接如实告知当前无付费生成式修图 API，暂不支持局部重绘**，不要用 PIL 硬画色块敷衍交付。

## 3. 交付前自检
- 生成结果图后，必须调用 `read` 查看成图效果，确认无明显裁切错位或全白/全黑异常，再连同简明说明用 `deliver_file` 发给对方。
