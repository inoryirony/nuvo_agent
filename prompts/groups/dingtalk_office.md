# 钉钉部门知识库、白名单群读取与办公查询规程（能力组 `dingtalk_office`）

> 适用工具：`workspace_list_spaces`、`workspace_browse`、`workspace_read_doc`、`workspace_download_file`、`workspace_write_doc`、`workspace_upload_file`、`dws_chat_list_groups`、`dws_chat_read_messages`、`dws_chat_download_media`、`my_todo`、`my_calendar`、`my_attendance`、`my_approvals`、`announcements`、`contact_query`、`oa_query`、`report_query`、`hr_query`、`wiki_browse`、`health_check`

## 1. 钉钉部门知识库读写与附件管理（`dws_workspace`）

- **标准访问路径**：先调 `workspace_list_spaces` 列出当前用户可见的部门知识库空间，再用 `workspace_browse` 浏览目录节点，随后按需调用 `workspace_read_doc` 读正文或 `workspace_download_file` 下载附件；需要新建/修改文档或上传文件时，在私聊会话中使用 `workspace_write_doc` / `workspace_upload_file`。
- **实时权限与私密空间隔离**：每个空间的可见性、私密空间「仅限私聊」约束及 `READER`/`DOWNLOADER`/`EDITOR`/`MANAGER` 角色均由服务端实时强制校验；群聊不得读取或转述仅限私聊的部门空间内容。
- **与 `wiki_browse` 的分工**：`wiki_browse` 仅用于企业自建应用 OpenAPI 浏览知识库空间与目录结构，所有文档正文读写、导出及文件上传下载统一走 `workspace_*` 工具。

## 2. 白名单业务群消息与媒体读取（`dws_chat_*`）

- **仅限私聊 + 白名单门禁**：`dws_chat_list_groups`、`dws_chat_read_messages`、`dws_chat_download_media` 仅限私聊调用，且严格受 `chat-groups.json` 群白名单与用户/部门 ACL 控制；未在白名单内的群一律拒绝读取，不得通过 `dws` CLI 绕过。
- **按需拉取与信息脱敏**：读取群消息时尽量指定时间范围或条数上限，避免一次性拉取超大历史；跨会话汇总只提炼与当前提问相关的事实，不把无关同事的闲聊或隐私带出原群。

## 3. 钉钉企业应用只读办公查询（`dingtalk_office`）

- **个人自助只读（全员私聊）**：`my_todo`（待办）、`my_calendar`（日程）、`my_attendance`（考勤打卡）、`my_approvals`（本人审批）、`announcements`（公司公告）、`health_check`（通道健康检查）；个人数据严格绑定当前发件人，绝不代查他人待办/考勤。
- **管理域只读（默认仅 owner/授权角色）**：`contact_query`（通讯录，非私聊自动脱敏 PII）、`oa_query`（钉钉 OA 模板与实例，注意与套打凭证 `oa_voucher` 区分）、`report_query`（日报/周报）、`hr_query`（人事考勤汇总，仅私聊）、`wiki_browse`（知识库目录只读）。

## 4. `dws api` 应用身份进阶接口规范与红线

- **应用身份调用硬约束**：钉钉在线写入与扩展接口仅以机器人应用身份走 `dws api <METHOD> <PATH> [--data JSON] [--params JSON] --yes`；严禁使用 `dws sheet/doc/todo/contact` 等不可用的个人子命令；查询参数必须通过 `--params` 传递，禁止拼在路径中；Git Bash 路径前须加 `MSYS_NO_PATHCONV=1`。
- **发件人与消息发送红线**：发件人 `userid` 来自运行环境注入的 `DWS_TASK_CONTEXT_FILE`，严禁猜测；查 `unionId` 用 `dws api POST https://oapi.dingtalk.com/topapi/v2/user/get --data '{"userid":"<userId>"}'`。给第三方发钉钉消息必走 `send_message`、当前会话回复必走 `report`，严禁用 `dws api` 直调 `oToMessages/batchSend` 或 `groupMessages/send` 绕过。
- **本人 / owner 可用应用接口**：
  - 待办：`POST /v1.0/todo/users/<unionId>/tasks`（含 `subject`/`description`/`dueTime`/`executorUnionIds`/`creatorId`/`participantUnionIds`/`priority`）；删除 `DELETE /v1.0/todo/users/<unionId>/tasks/<taskId>`。
  - 通讯录：`POST /topapi/v2/user/get`、`POST /topapi/v2/department/listsub` 与姓名/手机号查询（`Contact.User.Read`，只读亦可优先用 `contact_query`）。
  - 钉盘：查空间 `GET /v1.0/drive/spaces --params '{"unionId":"<unionId>","spaceType":"org","maxResults":"20"}'`；**文件与目录操作一律走新版 `/v1.0/storage/...`（严禁使用已废弃的 `/v1.0/drive/spaces/.../files`）**——列目录 `GET /v1.0/storage/spaces/<spaceId>/dentries`、全量列 `POST .../dentries/listAll`、元信息 `POST .../dentries/<dentryId>/query`、下载链接 `POST .../dentries/<dentryId>/downloadInfos/query`、上传凭证 `POST .../files/uploadInfos/query`（`protocol:HEADER_SIGNATURE, multipart:false`）。
  - 钉钉表格（`Document.Workbook.Read/Write`）：仅操作已存在表格，`workbookId` 取自对方链接 `https://alidocs.dingtalk.com/i/nodes/<uuid>`（无链接先索要，不编造），`iframeQuery=sheet_range%3D<sheetId>_...` 指示选中区域；列/建工作表 `/v1.0/doc/workbooks/<workbookId>/sheets`（`--params '{"operatorId":"<unionId>"}'`），单元格读写 `/ranges/<A1:B2>`；正式修改前先读原值、改完读回确认。
  - 钉钉文档（`Document.Document.Write`）：写入路径未核对不猜测，需要时请对方建好文档发链接或用 `deliver_file` 交付 Word/PDF。
  - AI 表格（`Notable.Base.Read.All/Write.All`）：`/v1.0/notable/bases/<baseId>/sheets/<sheetIdOrName>/records`（`baseId` 来自 alidocs 链接）。
  - 群管理：`qyapi_chat_manage` / `qyapi_chat_read`。
- **角色分级与应用身份硬限制**：管理员可用待办、通讯录、文档/表格与群；其他联系人可代建待办与文档/表格（标题以「提出人姓名-主题-日期」开头并回复链接）、查通讯录，不做群管理与越权代发。应用身份不支持群消息置顶、置顶群公告、枚举全公司群；通讯录受可见范围限制；报 404 或查不到人立即停下原样报错误码，不猜路径绕过，同一命令不重试超过一次，不执行授权登录或安装命令；`shell_guard` 拦截后立即止步不换参数重试。
- **管理员核对已知群名**：优先读取 `D:/work/erp-pilot/lanes/_index.md` 与 `events.jsonl` 中的 `conversation_title`，**禁止调用已失效的 `topapi/chat/get`**。
