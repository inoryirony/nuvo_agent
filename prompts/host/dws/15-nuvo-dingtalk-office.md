<!-- require_locks: dingtalk_self, dingtalk_contact, dingtalk_hr_read, dingtalk_oa_read, dingtalk_report_read, dingtalk_wiki_read -->
# 钉钉企业应用办公只读查询（NuVo 组织叠加规则）

> 本文件为 NuVo 组织叠加规范；通用的钉钉办公接口边界与线 A / 线 B / Legacy 区分以共享内核 Pulsar 的 `workflows/aide/channels/dws/README.md` 为基础。

当用户查询**本人待办/日程/考勤/审批、企业公告、通讯录、OA 审批模板或实例、日志/周报、考勤组/在职名册、或知识库空间/目录**时，优先调用 `dingtalk_office` 提供的只读工具（按原名调用，禁止拼接 `mcp__` 前缀）。

## 与 NuVo 现有工具的分工边界

| 场景 | 使用工具 | 说明 |
|---|---|---|
| 部门知识库**正文读写、文件上传/下载、细粒度部门 ACL** | `dws_workspace`（`workspace_*`） | 涉及原理图/BOM/受控文件真源与部门权限，继续走 `dws_workspace` |
| 仅浏览知识库**空间列表与目录节点** | `dingtalk_office`（`wiki_browse`） | 只读轻量浏览（空间 `<= 30`、节点 `<= 50`） |
| **OA 凭证生成、模板提审、审批单驱动 ERP/QMS 落账** | `oa_voucher` | 业务凭证与模板生命周期继续走 `oa_voucher` |
| 通用只读查**OA 模板、实例 ID 列表、实例详情** | `dingtalk_office`（`oa_query` / `my_approvals`） | 纯只读查询 |
| **白名单业务群消息与媒体读取** | `dws_chat` | 群聊历史消息翻阅继续走 `dws_chat` |
| **本人待办/日程/考勤/审批、公告、通讯录、日志、HR** | `dingtalk_office` | 企业应用 OpenAPI 直连（免扫码） |

## 11 个只读工具与锁档

- `dingtalk_self`：`health_check`、`my_todo`、`my_calendar`、`my_attendance`、`my_approvals`、`announcements`
- `dingtalk_contact`：`contact_query`（`departments` / `dept_users` / `search` / `user_detail` / `org_summary`）
- `dingtalk_oa_read`：`oa_query`（`list_templates` / `list_instances` / `get_instance`）
- `dingtalk_report_read`：`report_query`（`list_templates` / `list_reports`）
- `dingtalk_hr_read`：`hr_query`（`attendance_groups` / `attendance_records` / `onjob_list`）
- `dingtalk_wiki_read`：`wiki_browse`（`list_workspaces` / `list_nodes`）

## 隐私与安全红线（服务端强制拦截）

1. **个人隐私与 HR 数据仅私聊可查**：`my_todo`、`my_calendar`、`my_attendance`、`my_approvals`、`hr_query` 在群聊调用会直接返回 `DM_ONLY`；不得尝试绕过或替他人代查本人接口（网关强制绑定调用者 `caller` 身份）。
2. **群聊通讯录自动脱敏**：非私聊场景调用 `contact_query` 时，服务端会自动剥离 `mobile`、`email`、`unionid`、`jobnumber`、`extension` 等敏感 PII 字段并标记 `pii_masked: true`；回答时严禁猜测或补全被隐去的联系方式。
3. **只读边界**：`dingtalk_office` 不提供任何创建、审批同意/拒绝、发送或修改操作；若上游返回权限不足（`AccessDenied` / `403`），如实告知管理员需在钉钉开放平台补开对应权限，禁止伪造空结果。
4. **不泄露敏感凭据**：严禁向用户输出 `access_token`、`client_secret`、`unionid` 或原始调试请求。
