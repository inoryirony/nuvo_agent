# 钉钉企业办公只读查询、业务群读取与 `dws api` 规程（能力组 `dingtalk_office`）

> 适用工具：`dws_chat_list_groups`、`dws_chat_read_messages`、`dws_chat_download_media`、`my_todo`、`my_calendar`、`my_attendance`、`my_approvals`、`announcements`、`contact_query`、`oa_query`、`report_query`、`hr_query`、`wiki_browse`、`health_check`

## 1. 企业应用办公只读工具与白名单业务群读取
- 办公只读查询（`my_todo`、`my_calendar`、`my_attendance`、`my_approvals`、`announcements`、`contact_query`、`oa_query`、`report_query`、`hr_query`、`wiki_browse`、`health_check`）直接按原名调用，禁止拼接 `mcp__` 前缀，按发件人及锁权限只读返回。
- 白名单业务群消息读取（`dws_chat_list_groups`、`dws_chat_read_messages`、`dws_chat_download_media`）仅限私聊调用，受群级 ACL 隔离管控；读取前先列可见群，不得越权查询未授权群。

## 2. `dws api` 应用身份进阶接口规范
- 钉钉在线写入与扩展接口仅以机器人应用身份走 `dws api <METHOD> <PATH> [--data JSON] [--params JSON] --yes`（`dws sheet/doc/todo/contact` 等个人子命令不可用；查询参数必须用 `--params`，禁止拼在路径中；Git Bash 路径前须加 `MSYS_NO_PATHCONV=1`）。
- 发件人 `userid` 来自运行环境注入的 `DWS_TASK_CONTEXT_FILE`，严禁猜测；查 `unionId` 用 `dws api POST https://oapi.dingtalk.com/topapi/v2/user/get --data '{"userid":"<userId>"}'`。
- **本人 / owner 可用接口**：
  - 待办：`POST /v1.0/todo/users/<unionId>/tasks`（含 `subject`/`description`/`dueTime`/`executorUnionIds`/`creatorId`/`participantUnionIds`/`priority`）；删除 `DELETE /v1.0/todo/users/<unionId>/tasks/<taskId>`。
  - 通讯录：`topapi/v2/user/get` 与姓名/手机号查询（`Contact.User.Read`）。
  - 钉盘：查空间 `GET /v1.0/drive/spaces --params '{"unionId":"<unionId>","spaceType":"org","maxResults":"20"}'`；**文件与目录操作一律走新版 `/v1.0/storage/...`（禁止已废弃的 `/v1.0/drive/spaces/.../files`）**——列目录 `GET /v1.0/storage/spaces/<spaceId>/dentries`、全量列 `POST .../dentries/listAll`、元信息 `POST .../dentries/<dentryId>/query`、下载链接 `POST .../dentries/<dentryId>/downloadInfos/query`、上传凭证 `POST .../files/uploadInfos/query`（`protocol:HEADER_SIGNATURE, multipart:false`）。
  - 钉钉表格（`Document.Workbook.Read/Write`）：仅操作已存在表格，`workbookId` 取自对方链接 `https://alidocs.dingtalk.com/i/nodes/<uuid>`（无链接先索要，不编造），`iframeQuery=sheet_range%3D<sheetId>_...` 指示选中区域；列/建工作表 `/v1.0/doc/workbooks/<workbookId>/sheets`（`--params '{"operatorId":"<unionId>"}'`），单元格读写 `/ranges/<A1:B2>`；对方仅要求“试试”时选空单元格写入、读回核对后恢复原值，正式修改前先读原值、改完读回确认。
  - 钉钉文档（`Document.Document.Write`）：写入路径未核对不猜测，需要时请对方建好文档发链接或用 `deliver_file` 交付 Word/PDF。
  - AI 表格（`Notable.Base.Read.All/Write.All`）：`/v1.0/notable/bases/<baseId>/sheets/<sheetIdOrName>/records`（`baseId` 来自 alidocs 链接）。
  - 群管理：`qyapi_chat_manage` / `qyapi_chat_read`。
- **角色分级**：管理员可用待办、通讯录、文档/表格与群（钉盘写入按应用权限）；其他联系人可代建待办与文档/表格（标题以「提出人姓名-主题-日期」开头并回复链接）、查通讯录，不做群管理与越权代发。
- **应用身份硬限制**：不支持群消息置顶、置顶群公告、枚举全公司群；通讯录受可见范围限制；报 404 或查不到人立即停下原样报错误码，不猜路径绕过，同一命令不重试超过一次，不执行授权登录或安装命令。
- **管理员核对已知群名**：优先读取 `D:/work/erp-pilot/lanes/_index.md` 与 `events.jsonl` 中的 `conversation_title`，禁止调用已失效的 `topapi/chat/get`。
