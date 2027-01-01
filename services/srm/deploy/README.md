# SRM 微信服务号公网部署脚手架（`services/srm/deploy`）

本目录提供两种主机方案的零手工续期 HTTPS 反向代理与环境变量模板，待马总与徐总拍板主机落点后任选其一即可上线。

## 两种主机方案对比

| 维度 | 方案 A：沿用世导现有主机（`119.37.199.104` / IIS 8.5） | 方案 B：公司实名新购阿里云杭州轻量应用服务器（Linux） |
|---|---|---|
| ICP 备案等待 | 沿用现有 `浙ICP备19001439号-1`，免新增接入等待 | 需给 `hzsamko.com` 办「新增接入备案」（审核期间原官网解析不动） |
| 证书自动续期 | `win-acme` + IIS ARR / URL Rewrite（HTTP-01，无需加 DNS TXT；须确认服务器已启用 TLS 1.2 套件） | `Caddy` 原生自动签发与续期（`Caddyfile.example`，无需加 DNS TXT） |
| 内网穿透 | `frps`（`proxyBindAddr = "127.0.0.1"` + `allowPorts = 18950`）↔ 公司机房 `frpc` | 同左 |
| 微信 IP 白名单 | 填 `119.37.199.104`；内网 SRM 经公网机出口代理调用微信 API | 填新轻量机公网 IP；同左 |

## 关键安全边界

1. **严禁将 `demo/server.py` 沙箱接口直接暴露到公网**：`Caddyfile.example` 已默认只放行白名单路由（`/`、`/orders`、`/applications`、`/notes`、`/history`、`/static/*`、`/MP_verify_*.txt`、`/api/health`、`/api/wechat/*`），并显式阻断 `/api/state`、`/api/reset` 等沙箱路由。正式业务接口上线时须使用带 `session_token` 鉴权的独立生产入口。
2. **仅公网放行 `80/443`（HTTPS）与 `7000`（`frps` 强制 TLS + 64 位随机 token）**：`frps.toml.example` 已锁定 `proxyBindAddr = "127.0.0.1"` 与 `allowPorts = [{ single = 18950 }]`，绝不暴露 `1433`、`3389`、`18950` 到公网。
3. **微信消息加解密模式**：公众号后台「服务器配置」请选择**明文模式**（全程走 HTTPS TLS 传输；当前后端遇 `encrypt_type=aes` 会明确返回 `501` 避免静默吞错）。
4. **凭据隔离**：`SRM_WECHAT_APP_SECRET`、`SRM_WECHAT_TOKEN`、`SRM_WECHAT_SESSION_SECRET` 只写入受限权限环境文件，严禁提交 Git 或发到钉钉群/聊天。

## 徐总交接后 5 步上线验收

1. 填好 `wechat-env.example` 对应真实参数并把 `MP_verify_*.txt` 放入 `SRM_WECHAT_VERIFY_DIR`；启动/重载 SRM 服务。
2. 验证 `curl -fsS https://srm.hzsamko.com/api/health` 返回 `{"ok": true, "wechat": {"configured": true, ...}}`。
3. 验证 `curl -fsS https://srm.hzsamko.com/MP_verify_<xxx>.txt` 可公网读取，通知徐总在微信后台保存网页授权域名与 JS 安全域名。
4. 在微信后台保存服务器配置 URL `https://srm.hzsamko.com/api/wechat/callback` 与 Token（明文模式，触发 `GET /api/wechat/callback` 验签返回 `echostr`）；如需一键同步自定义菜单，可执行：
   `python -c "from services.srm.wechat import WeChatApiClient, WeChatConfig; WeChatApiClient(WeChatConfig.from_env()).sync_custom_menu()"`
5. 微信内点击自定义菜单 `/orders`、`/applications`、`/notes`、`/history` 验证 OAuth 授权（含 `state` 校验）、预留手机号绑定、类目模板消息推送与失败审计/降级。
