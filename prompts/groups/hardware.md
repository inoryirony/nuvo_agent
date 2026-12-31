# 元器件行情、多渠道检索与 EDA 只读审计规程（能力组 `hardware`）

> 适用工具：`ickey_query`、`part_provider_status`、`part_search`、`part_compare_bom`、`eda_inspect_altium`、`eda_check_bom`、`eda_inspect_apx`

## 1. 云汉芯城行情查询（`ickey_query`）
- 只读查询、不下单：`list` 看可查项、`search` 按型号查货（`kw`/`qty`/`maf`/`exact`）、`sku` 按 SKU 查价、`quote` 做 BOM 配单询价、`orders`/`order` 查订单。
- `export` 参数只填目标文件名（不带路径），生成 Excel 后自动推送。
- 访问权限由白名单控制：返回未开通时照原话说明，若非管理员手动停用，可引导对方在私聊中自助开通（`access_self_grant(kind="ickey", target="ickey")`）。

## 2. 多渠道元器件检索与 BOM 比价
- 先加载 `part-search` skill，先调 `part_provider_status` 核实 Mouser/DigiKey/立创等渠道的 Key 配置状态，再调 `part_search` / `part_compare_bom` 并与 `ickey_query` 交叉核对。
- 未配置 Key 或接口受限的渠道如实说明，严禁编造库存或价格。

## 3. 外部询价防泄漏红线
- 发往外部元器件平台的请求**只允许携带型号、厂牌、数量**，严禁附带客户名、采购价、供应商名称、内部项目名或成本信息，严禁通过 curl 或 `web_search` 外发完整 BOM。

## 4. Altium / BOM / APx EDA 只读审计
- 使用 `eda_inspect_altium`、`eda_check_bom`、`eda_inspect_apx` 在授权目录内执行只读核查；所有位号、封装、参数差异与测试结论均以工具实际解析结果为准，禁止肉眼臆测。
