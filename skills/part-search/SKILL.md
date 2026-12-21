---
name: part-search
description: 需要查询电子元器件参数、多渠道行情（Mouser/DigiKey/立创/云汉芯城）、BOM 批量比价、交期/生命周期/停产/RoHS 或替代料选型时加载本 skill。
---

# part-search — 多渠道元器件检索与 BOM 比价

组合使用多渠道底座 `mcp__part_search__*`（国际/立创渠道）与现有 `ickey_query`（云汉芯城国内现货）。

## 1. 调用顺序
1. **先查渠道就绪状态**：调用 `mcp__part_search__part_provider_status` 确认 Mouser / DigiKey / LCSC 哪些已配置 API Key。
2. **查单颗料 / 参数 / 货源**：
   - 有已配置渠道时调 `mcp__part_search__part_search`；
   - 国内现货/人民币含税价同步或兜底查 `ickey_query`；
   - 如果海外渠道 Key 尚未配置，**如实写明「目前仅云汉芯城在线，Mouser/DigiKey/立创待管理员配置 API Key 后启用」**，严禁编造库存、交期或报价。
3. **BOM 批量比价**：调用 `mcp__part_search__part_compare_bom`，自动按精确 MPN 匹配、同币种阶梯价对比，标出停产（NRND/Obsolete）、无库存或单源风险料。

## 2. 信息脱敏红线
- 发往任何外部元器件接口的查询词**只允许包含型号（MPN）、厂牌、封装、电气参数、数量**；
- **严禁带入**客户名称、项目代号、内部物料编码、罗孚历史采购价或供应商名称。
