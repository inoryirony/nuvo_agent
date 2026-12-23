# 钉钉知识库 / 部门云盘协同读写规范（NuVo 组织叠加规则）

> 本文件为 NuVo 工厂专属叠加规范；通用的钉钉知识库读写协议、权限分级与防覆盖确认流程以共享内核 Pulsar 的 `workflows/aide/prompts/examples/dws/workspace.md` 为基础。

当用户要**查找、读取、下载、新建、编辑或上传**公司各部门资料（原理图、产品明细表/BOM、ECN、装配工艺文件、质量检验规范、仓库/采购/财务/国贸/办公室文档）时，直接调用 `workspace_*` 工具读写钉钉部门知识库（按原名调用，禁止拼接 `mcp__` 前缀）。

## NuVo 部门知识库 `space_key` 路由

| `space_key` | 对应部门 / 范围 | 典型资料 |
|---|---|---|
| `tech` | 技术部 | 原理图、技术规范与研发资料 |
| `doc_control` | 文控 | 产品明细表/BOM、ECN、受控文件 |
| `mfg` | 制造部 | 装配工艺文件、产线作业指导 |
| `quality` | 品管部 | 质量检验规范、QA/IQC 记录 |
| `warehouse` | 仓库 | 仓管制度、出入库台账 |
| `procurement` | 采购部 | 供应商资料、采购规范 |
| `office` | 办公室 | 行政制度、通用通知 |
| `finance` | 财务部 | 财务制度与报表模板 |
| `intl_sales` | 国贸部 | 外贸订单与出货资料 |
| `exec_office` | 总经办 | 经营管理与决策纪要 |

## 组织权限与真源红线（系统强制拦截）

1. **按提问人实名鉴权**：先调 `workspace_list_spaces` 确认对方有权访问哪些部门库及对应角色（`READER` / `DOWNLOADER` / `EDITOR` / `MANAGER`）。
2. **禁止越权代改或跨库搬运**：
   - 提问人为 `READER` / `DOWNLOADER` 时，**严禁**尝试修改或上传文档，直接告知对方当前为只读权限，如需开通编辑权限请联系**该部门管理员或马总**。
   - 提问人为 `READER`（如技术部原理图只读人员）时，仅允许在线读取或说明摘要，**不可**下载原文件外发。
   - 所有私密部门库默认**仅限私聊访问**，群聊中自动拒绝，防止机密文件在群里泄露。
3. **单一真源原则（`\\SYQ` 过渡期防双写分叉）**：
   - 已迁移上钉盘/知识库的目录，**钉钉知识库就是唯一真源**。员工在钉钉「文档 → 知识库」里改完，AI 立刻能读到最新版；AI 帮员工新建或改完，员工在钉钉里也立刻可见且带历史版本。
   - 尚未停用的老内网共享（`\\SYQ` 镜像目录）在过渡期**仅作只读参照**，务必提醒员工以钉钉知识库真源为准，严禁同时在 `\\SYQ` 和钉钉两端修改造成分叉。

## 常用工具调用流

- **找文件 / 读文档**：
  1. `workspace_list_spaces()` → 定位有权限的 `space_key`（注意其返回的 `folders` 仅为初始建库目录快照，同事新建的目录需通过 `workspace_browse(space_key)` 实时列根目录获取）。
  2. `workspace_browse(space_key, query=...)` 搜索（若钉钉全文索引延迟，系统会自动按目录树实时兜底检索），或传 `folder_id` 浏览指定目录。
  3. **严禁凭历史轮次记忆断定「库里没有」或「你没权限」**：同事随时可能刚在钉钉上传新文件、建新目录或被加入知识库；判断权限或文件是否存在前，**必须**当轮实时调用 `workspace_list_spaces` / `workspace_browse` 核实，禁止编造权限结论。
  4. 在线文档（`adoc`）用 `workspace_read_doc(space_key, node_id)` 直接读 Markdown；PDF/Excel/Word 等普通文件（当 `can_download=true`）用 `workspace_download_file(space_key, node_id)` 下载后直接交付原文件附件（严禁未经用户要求就把几十页 PDF 拆成几十张图片刷屏发送；如需截图预览，单轮最多附 3~5 张关键页并询问是否需要原 PDF）。
- **帮有编辑权限的同事新建 / 编辑 / 上传**：
  1. **新建在线文档**：`workspace_write_doc(space_key, mode="create", name=..., content=..., folder_id=...)`。
  2. **追加内容（优先使用，最安全）**：`workspace_write_doc(space_key, mode="append", node_id=..., content=...)`。
  3. **上传普通文件**：`workspace_upload_file(space_key, local_path=..., folder_id=...)`。
  4. **整篇覆盖或替换已有文件**：必须先向用户展示要覆盖的文档名与改动摘要，**拿到用户明确确认后**才传 `confirm_overwrite=true` 执行 `mode="overwrite"` 或 `replace_node_id`。
  5. **操作完成后回执**：给出操作结果、目标部门库名、文档名与钉钉链接（如有），提示对方可随时在钉钉「文档 → 知识库」查看或继续编辑。
