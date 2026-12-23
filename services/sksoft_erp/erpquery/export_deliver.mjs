#!/usr/bin/env node
/**
 * export_deliver.mjs — 把 erp_query 导出的文件交付到发起人自己的电脑上。
 *
 * 规则（2026-11-26 MAXU 拍板）：
 *   1. 所有导出一律以「企微文件消息」推给发起这次查询的人（chat_id = 企微 userid），
 *      用户在企微电脑端/手机端点开即保存到本机；服务器 exports 里的备份照旧保留。
 *   2. 超过企微文件消息体积上限的文件，放到内网共享目录（按用户分子目录），
 *      返回 UNC 路径让用户直接打开，不再尝试推送。
 *   3. 图片（.png/.jpg，图表等）按企微图片消息发，聊天里直接显示，不落成文件；
 *      上限 10MiB，超限同样转共享目录。
 *   4. 钉钉渠道（会话上下文 channel=dws）改走机器人 OpenAPI：media/upload → sampleFile/sampleImage，
 *      上限 20MiB，超限同样转共享目录（2026-12-05 钉钉切换）。
 *
 * 用法：
 *   node export_deliver.mjs --file <绝对路径> --user <企微 userid> [--label <目录名>] [--dry-run]
 * 输出：一行 JSON {mode:"pushed"|"share"|"skipped"|"failed", message, path, size, detail}
 *   message 是可直接转述给用户的中文一句话。
 *
 * 环境变量：
 *   DWS_WECOM_CLI_BIN      wecom-cli 的 node bin 路径（默认全局安装位置）
 *   DWS_EXPORT_SHARE_DIR   共享目录本机路径（默认 D:/work/sksoft-erp/exports/_share）
 *   DWS_EXPORT_SHARE_NAME  SMB 共享名（默认 erp-exports）
 *   DWS_EXPORT_SHARE_HOST  共享主机名（默认本机 hostname）
 *   DWS_EXPORT_SHARE_UNC   直接指定 UNC 前缀（优先于 SHARE_NAME/HOST）
 *   DWS_EXPORT_FILE_LIMIT 企微文件消息上限（字节，默认 20MiB）
 *   DWS_EXPORT_IMAGE_LIMIT 企微图片消息上限（字节，默认 10MiB）
 */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";

const BIN = process.env.DWS_WECOM_CLI_BIN || "C:\\Users\\pc\\AppData\\Roaming\\npm\\node_modules\\@wecom\\cli\\bin\\wecom.js";
const LIMIT = Number(process.env.DWS_EXPORT_FILE_LIMIT || 20 * 1024 * 1024);
// 图片走企微图片消息（聊天里直接显示，不落成文件），上限 10MiB、仅 JPG/PNG。
const IMAGE_EXT = new Set([".png", ".jpg", ".jpeg"]);
const IMAGE_LIMIT = Number(process.env.DWS_EXPORT_IMAGE_LIMIT || 10 * 1024 * 1024);
const SHARE_DIR = process.env.DWS_EXPORT_SHARE_DIR || "D:/work/sksoft-erp/exports/_share";
const SHARE_NAME = process.env.DWS_EXPORT_SHARE_NAME || "erp-exports";
const SHARE_HOST = process.env.DWS_EXPORT_SHARE_HOST || os.hostname();
const SHARE_UNC = process.env.DWS_EXPORT_SHARE_UNC || `\\\\${SHARE_HOST}\\${SHARE_NAME}`;

function parseArgs(argv) {
	const out = {};
	for (let i = 0; i < argv.length; i++) {
		const a = argv[i];
		if (!a.startsWith("--")) continue;
		const key = a.slice(2);
		if (key === "dry-run") out.dryRun = true;
		else out[key] = argv[++i];
	}
	return out;
}

/** 目录/文件名只留安全字符，避免用户 id 或文件名里的怪字符穿透路径。 */
function safe(s, fallback = "unknown") {
	const v = String(s || "").replace(/[^0-9A-Za-z\u4e00-\u9fff._-]+/g, "_").replace(/^[._]+/, "").slice(0, 60);
	return v || fallback;
}

function cli(args, cwd) {
	const r = spawnSync(process.execPath, [BIN, ...args], { cwd, encoding: "utf8", maxBuffer: 64 * 1024 * 1024, timeout: 300000 });
	return { status: r.status, out: (r.stdout || "") + (r.stderr || ""), raw: r.stdout || "" };
}

function jsonFrom(text) {
	try {
		return JSON.parse(text.slice(text.indexOf("{"), text.lastIndexOf("}") + 1));
	} catch {
		return null;
	}
}

function pushToWecom(file, chatId, dryRun) {
	const extra = dryRun ? ["--dry-run"] : [];
	// wecom-cli 只读得到「它自己启动时所在目录」和账户 Temp 文件夹里的文件，否则上传报
	// 893006 目标路径超出可访问范围。机器人服务的工作目录是 dws-chat-agent，导出文件在别处，
	// 所以上传这一步在文件所在目录里启动（发送那一步不读文件，不受影响）。
	const dir = path.dirname(path.resolve(file));
	const isImage = IMAGE_EXT.has(path.extname(file).toLowerCase());
	const up = cli(["media", "upload", "--file-path", file, "--type", isImage ? "image" : "file", ...extra], dir);
	const upJson = jsonFrom(up.raw);
	const mediaId = (upJson && (upJson.media_id || upJson.mediaId)) || (dryRun ? "DRY_RUN" : "");
	if (up.status !== 0 || !mediaId) return { ok: false, detail: `upload: ${up.out.slice(0, 300)}` };
	const send = isImage
		? cli(["message", "aibot", "send", "--chat-id", chatId, "--msg-type", "image",
			"--image", JSON.stringify({ media_id: mediaId }), ...extra])
		: cli(["message", "aibot", "send", "--chat-id", chatId, "--msg-type", "file",
			"--file", JSON.stringify({ media_id: mediaId }), ...extra]);
	if (send.status !== 0) return { ok: false, detail: `send: ${send.out.slice(0, 300)}` };
	if (!dryRun) {
		const sendJson = jsonFrom(send.raw);
		const errcode = sendJson && (sendJson.errcode ?? sendJson.errCode ?? sendJson.error?.errcode);
		if (errcode !== undefined && Number(errcode) !== 0) return { ok: false, detail: `send: ${send.out.slice(0, 300)}` };
	}
	return { ok: true, detail: "" };
}

function toShare(file, label) {
	const dir = path.join(SHARE_DIR, safe(label));
	fs.mkdirSync(dir, { recursive: true });
	const dest = path.join(dir, path.basename(file));
	if (path.resolve(dest) !== path.resolve(file)) fs.copyFileSync(file, dest);
	return { dest, unc: `${SHARE_UNC}\\${safe(label)}\\${path.basename(file)}` };
}

/** 会话上下文（Pulsar runner 注入）：channel=dws 表示当前是钉钉机器人会话。 */
function taskContext() {
	const f = process.env.DWS_TASK_CONTEXT_FILE;
	const raw = f ? (fs.existsSync(f) ? fs.readFileSync(f, "utf8") : "") : (process.env.DWS_TASK_CONTEXT || "");
	try { return JSON.parse(raw); } catch { return null; }
}

/**
 * 钉钉渠道：以机器人应用身份走 OpenAPI（应用凭据 DWS_CLIENT_ID/DWS_CLIENT_SECRET，不需要个人登录）。
 * media/upload 取 mediaId，再按单聊/群聊发 sampleFile / sampleImage 消息。
 */
async function pushToDingtalk(file, ctx, dryRun, target) {
	const clientId = process.env.DWS_CLIENT_ID || "";
	const clientSecret = process.env.DWS_CLIENT_SECRET || "";
	const sendToGroup = ctx.chat_type === "group" && target === "group";
	if (!clientId || !clientSecret) return { ok: false, detail: "dingtalk: DWS_CLIENT_ID/DWS_CLIENT_SECRET 未配置", sentTo: sendToGroup ? "group" : "dm" };
	if (dryRun) return { ok: true, detail: "dry-run", sentTo: sendToGroup ? "group" : "dm" };
	const tok = await fetch("https://api.dingtalk.com/v1.0/oauth2/accessToken", {
		method: "POST", headers: { "content-type": "application/json" },
		body: JSON.stringify({ appKey: clientId, appSecret: clientSecret }),
	}).then((r) => r.json());
	if (!tok.accessToken) return { ok: false, detail: `token: ${JSON.stringify(tok).slice(0, 300)}` };
	// 钉钉单聊消息不支持 sampleImage（实测 invalidParameter.msgKey.invalid），图片也按文件卡片发。
	const ext = path.extname(file).toLowerCase();
	const isImage = [".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"].includes(ext);
	const mediaType = isImage ? "image" : "file";
	const form = new FormData();
	form.append("media", new Blob([fs.readFileSync(file)]), path.basename(file));
	const up = await fetch(`https://oapi.dingtalk.com/media/upload?access_token=${tok.accessToken}&type=${mediaType}`, {
		method: "POST", body: form,
	}).then((r) => r.json());
	if (up.errcode !== 0 || !up.media_id) return { ok: false, detail: `upload: ${JSON.stringify(up).slice(0, 300)}` };
	const msgKey = isImage ? "sampleImageMsg" : "sampleFile";
	const fileType = (ext.replace(/^\./, "") || "bin").slice(0, 16);
	// msgParam 在机器人消息接口是 JSON 字符串嵌套
	const msgParam = isImage
		? JSON.stringify({ photoURL: up.media_id })
		: JSON.stringify({ mediaId: up.media_id, fileName: path.basename(file), fileType });
	const url = sendToGroup
		? "https://api.dingtalk.com/v1.0/robot/groupMessages/send"
		: "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend";
	const body = sendToGroup
		? { robotCode: clientId, openConversationId: ctx.conversation_id, msgKey, msgParam }
		: { robotCode: clientId, userIds: [ctx.contact_id], msgKey, msgParam };
	const send = await fetch(url, {
		method: "POST",
		headers: { "x-acs-dingtalk-access-token": tok.accessToken, "content-type": "application/json" },
		body: JSON.stringify(body),
	}).then((r) => r.json());
	if (send.processQueryKey === undefined) return { ok: false, detail: `send: ${JSON.stringify(send).slice(0, 300)}`, sentTo: sendToGroup ? "group" : "dm" };
	return { ok: true, detail: "", sentTo: sendToGroup ? "group" : "dm" };
}

function humanSize(bytes) {
	if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
	if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
	return `${bytes} B`;
}

function emit(obj) {
	process.stdout.write(JSON.stringify(obj, null, 0) + "\n");
}

async function main() {
	const a = parseArgs(process.argv.slice(2));
	const file = a.file;
	const user = a.user;
	if (!file || !fs.existsSync(file)) {
		emit({ mode: "failed", message: "导出文件不存在，未推送。", path: file || "", size: 0, detail: "missing file" });
		return 1;
	}
	const ctx = taskContext();
	const isDingtalk = !!ctx && ctx.channel === "dws";
	const appName = isDingtalk ? "钉钉" : "企业微信";
	const size = fs.statSync(file).size;
	const sizeMb = humanSize(size);
	const label = safe(a.label || user || "unknown");
	const isImage = IMAGE_EXT.has(path.extname(file).toLowerCase());
	const noun = isImage ? "图片" : "文件";
	// 钉钉渠道图片按文件发，走文件上限。
	const limit = isImage && !isDingtalk ? IMAGE_LIMIT : LIMIT;
	if (!user) {
		const s = toShare(file, label);
		emit({ mode: "share", message: `未识别发起人，文件已放到共享目录：${s.unc}`, path: s.unc, size, detail: "no user id" });
		return 0;
	}
	if (size > limit) {
		const s = toShare(file, label);
		emit({
			mode: "share",
			message: `${noun} ${sizeMb}，超过${appName}${noun}消息上限，已放到共享目录：${s.unc}`,
			path: s.unc, size, detail: "over limit",
		});
		return 0;
	}
	const target = a.target === "group" ? "group" : "dm";
	const r = isDingtalk
		? await pushToDingtalk(file, ctx, !!a.dryRun, target)
		: pushToWecom(file, user, !!a.dryRun);
	if (r.ok) {
		const sentTo = isDingtalk ? (r.sentTo || "dm") : "dm";
		const inGroupCtx = isDingtalk && ctx.chat_type === "group";
		let msg;
		if (a.dryRun) {
			msg = `推送演练通过（${sizeMb}，target=${sentTo}），未实际发送。`;
		} else if (inGroupCtx && sentTo === "group") {
			msg = isImage
				? `图片已推送到当前群聊（${sizeMb}），点开即可查看。`
				: `文件已推送到当前群聊（${sizeMb}），点开即可保存到本机。`;
		} else if (inGroupCtx && sentTo === "dm") {
			msg = isImage
				? `图片已私聊推送给发起人（以文件形式，${sizeMb}，未发到群聊），点开即可查看。`
				: `文件已私聊推送给发起人（${sizeMb}，未发到群聊），点开即可保存到本机。`;
		} else {
			msg = isImage
				? (isDingtalk
					? `图片已发到你的钉钉会话（以文件形式，${sizeMb}），点开即可查看。`
					: `图片已发到你的企业微信会话（${sizeMb}）。`)
				: `文件已推送到你的${appName}会话（${sizeMb}），点开即可保存到本机。`;
		}
		emit({
			mode: "pushed",
			target: sentTo,
			message: msg,
			path: file, size, detail: a.dryRun ? "dry-run" : "",
		});
		return 0;
	}
	const s = toShare(file, label);
	emit({
		mode: "share",
		message: `文件推送到${appName}失败，已放到共享目录：${s.unc}`,
		path: s.unc, size, detail: r.detail,
	});
	return 0;
}

process.exit(await main());
