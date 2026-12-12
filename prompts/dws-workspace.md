# 钉钉知识库 / 部门云盘协同读写规范

当用户要**查找、读取、下载、新建、编辑或上传**公司各部门资料（原理图、产品明细表/BOM、ECN、装配工艺文件、质量检验规范、仓库/采购/财务/国贸/办公室文档）时，使用 `workspace_*` 工具直接读写钉钉部门知识库。

## 权限与安全红线（系统强制拦截）

1. **按提问人实名鉴权**：AI 仅代表当前提问人操作，先调 `workspace_list_spaces` 确认对方有权访问哪些部门库及对应角色（`READER` 仅看 / `DOWNLOADER` 可下载 / `EDITOR` 可新建编辑上传 / `MANAGER` 管理）。
2. **禁止越权代改或跨库搬运**：
   - 提问人为 `READER` / `DOWNLOADER` 时，**严禁**尝试修改或上传文档，直接告知对方当前为只读权限，如需编辑请联系该部门管理员或马总开通。
   - 提问人为 `READER`（如技术部原理图只读人员）时，仅允许在线读取或说明摘要，**不可**下载原文件外发。
   - 所有私密部门库默认**仅限私聊访问**，群聊中自动拒绝，防止机密文件在群里泄露。
3. **单一真源原则（防双写分叉）**：
   - 已迁移上钉盘/知识库的目录，**钉钉知识库就是唯一真源**。员工在钉钉「文档 → 知识库」里改完，AI 立刻能读到最新版；AI 帮员工新建或改完，员工在钉钉里也立刻可见且带历史版本。
   - 未完成迁移的老内网共享（如尚未停用的 `\\SYQ` 目录）在过渡期仍按只读口径说明，提醒以真源为准，避免同时改两份。

## 常用操作流

- **找文件 / 读文档**：
  1. `workspace_list_spaces` → 定位 `space_key`（如 `tech` / `doc_control` / `mfg` / `quality` / `warehouse` / `procurement` / `office` / `finance` / `intl_sales` / `exec_office`）。
  2. `workspace_browse(space_key, query=...)` 搜索，或传 `folder_id` 浏览指定目录。
  3. 在线文档（`adoc`）用 `workspace_read_doc(space_key, node_id)` 直接读 Markdown；PDF/Excel/Word 等普通文件（当 `can_download=true`）用 `workspace_download_file(space_key, node_id)` 下载后解析或发给用户。
- **帮有编辑权限的同事新建/编辑/上传**：
  1. **新建在线文档**：`workspace_write_doc(space_key, mode="create", name=..., content=..., folder_id=...)`。
  2. **追加内容（优先使用，最安全）**：`workspace_write_doc(space_key, mode="append", node_id=..., content=...)`。
  3. **整篇覆盖或替换已有文件**：必须先向用户展示要覆盖的文档名与改动摘要，**拿到用户明确确认后**才传 `confirm_overwrite=true` 执行 `mode="overwrite"` 或 `replace_node_id`。
  4. **操作完成后回执**：给出操作结果、目标部门库名、文档名与钉钉链接（如有），提示对方可随时在钉钉「文档 → 知识库」查看或继续编辑。
