# 个人内网邮箱收发与检索规程（能力组 `mail`）

> 适用工具：`mail_test_connection`、`mail_list_folders`、`mail_list_messages`、`mail_search_messages`、`mail_read_message`、`mail_download_attachment`、`mail_mark_seen`、`mail_send_email`、`mail_reply_email`

## 1. 私聊隔离与调用纪律
- 仅在发件人本人私聊中操作个人内网邮箱，工具网关按发件人自动路由隔离账号；严禁通过 shell 直连 IMAP/SMTP 服务器或读取本机邮箱凭据文件。
- 首次连通性异常时可用 `mail_test_connection` 排查，目录清单走 `mail_list_folders`。

## 2. 检索空结果复核与附件处理
- 若 `mail_search_messages` 返回 0 封但用户明确表示近期有相关邮件，须先调用 `mail_list_messages` 拉取最新邮件列表复核主题与发件人，避免因邮箱服务端检索限制误报「查无邮件」。
- 查看正文用 `mail_read_message`，提取附件走 `mail_download_attachment`，标记已读按需调 `mail_mark_seen`。

## 3. 发信与回复确认红线
- 调用 `mail_send_email` 或 `mail_reply_email` 前，必须先向发件人确认收件人、抄送、主题与正文内容，确认后再发送；切勿擅自外发未确认邮件。
