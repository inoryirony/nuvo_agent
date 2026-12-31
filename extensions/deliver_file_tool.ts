/**
 * deliver_file 服务工具扩展：
 *   把执行 Agent 自己生成的文件（matplotlib 图表 PNG、改好的 Excel/Word、HTML 可视化…）
 *   以聊天文件/图片消息发给当前联系人（企业微信按 contact_id=企微 userid 发；钉钉按会话上下文
 *   channel=dws 走机器人 OpenAPI）。LLM 碰不到收件人 id；文件路径限定在导出目录和系统临时目录之内，
 *   服务器上的配置、凭据发不出去。
 *   上传、推送、超限转共享目录都复用 export_deliver.mjs。
 *
 * 挂载：config.json 里 agents.pi-worker.options.extensions 加上本文件绝对路径；
 *   未配置 DWS_EXPORT_DELIVER_SCRIPT 或脚本不存在时不注册本工具（stderr 一行提示）。
 *
 * 环境变量：
 *   DWS_TASK_CONTEXT_FILE / DWS_TASK_CONTEXT  会话上下文 JSON（取 contact_id = 企微 userid）
 *   DWS_EXPORT_DELIVER_SCRIPT               export_deliver.mjs 路径（必填）
 *   DWS_ERP_EXPORT_DIR / DWS_QMS_EXPORT_DIR  允许发送的导出目录（缺省按各自项目下的 exports）
 *   DWS_DELIVER_EXTRA_DIRS                  额外允许的目录（可选，分号分隔）
 *   DWS_EXPORT_DELIVER_DRY_RUN=1            只演练不上传（测试用）
 */
import { Type } from "@earendil-works/pi-ai";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import { basename, dirname, isAbsolute, join, relative, resolve } from "node:path";
import { tmpdir } from "node:os";
import { readTaskContext } from "./_task_context";

function contactId(): string {
	return readTaskContext().rawContactId;
}

function safeRead(path: string): string {
	try {
		return readFileSync(path, "utf8");
	} catch {
		return "";
	}
}

function permIdCandidates(rawId: string): Set<string> {
	const s = String(rawId || "").trim();
	if (!s) return new Set();
	const low = s.toLowerCase();
	let bare = s;
	let prefix = "";
	if (low.startsWith("dws:")) { bare = s.slice(4).trim(); prefix = "dws"; }
	else if (low.startsWith("wecom:")) { bare = s.slice(6).trim(); prefix = "wecom"; }
	else if (low.startsWith("dingtalk:")) { bare = s.slice(9).trim(); prefix = "dws"; }
	if (!bare) return new Set();
	if (bare.startsWith("wob_")) return new Set([bare, `wecom:${bare}`, `dws:${bare}`]);
	if (prefix === "wecom") return new Set([bare, `wecom:${bare}`]);
	return new Set([bare, `dws:${bare}`]);
}

function resolvePermissionsFile(script: string): string {
	if (Object.hasOwn(process.env, "NUVO_PERMISSIONS_FILE")) return (process.env.NUVO_PERMISSIONS_FILE || "").trim();
	if (Object.hasOwn(process.env, "DWS_PERMISSIONS_FILE")) return (process.env.DWS_PERMISSIONS_FILE || "").trim();
	if (script) {
		const sibling = join(dirname(script), "..", "..", "erp-pilot", "permissions.json");
		if (existsSync(sibling)) return sibling;
	}
	return "";
}

/** 企微/钉钉 userid → ERP 操作员编号（优先 permissions.json，未命中再回退 erp-wecom-map.json；查不到就用 userid）。 */
function operatorLabel(wecomId: string): string {
	const script = process.env.DWS_ERP_QUERY_SCRIPT || "";
	const permFile = resolvePermissionsFile(script);
	if (permFile && existsSync(permFile)) {
		const permRaw = safeRead(permFile).replace(/^\uFEFF/, "");
		if (!permRaw) return wecomId;
		try {
			const identities = JSON.parse(permRaw)?.identities;
			if (!identities || typeof identities !== "object" || Array.isArray(identities)) return wecomId;
			const cands = permIdCandidates(wecomId);
			const hits: unknown[] = [];
			for (const pval of Object.values(identities)) {
				const ids = Array.isArray(pval) ? pval : (pval && typeof pval === "object" && Array.isArray((pval as { ids?: unknown }).ids) ? (pval as { ids: unknown[] }).ids : null);
				if (ids && ids.some((i) => typeof i === "string" && cands.has(i.trim()))) hits.push(pval);
			}
			if (hits.length > 1) return wecomId;
			if (hits.length === 1 && hits[0] && typeof hits[0] === "object" && !Array.isArray(hits[0])) {
				const ent = hits[0] as { accounts?: { erp?: unknown }; name?: unknown; bh?: unknown };
				const rawErp = ent.accounts?.erp;
				if (typeof rawErp === "string" && rawErp.trim() && rawErp.trim().toLowerCase() !== "ask") return rawErp.trim();
				if (rawErp && typeof rawErp === "object" && !Array.isArray(rawErp)) {
					const nv = (rawErp as Record<string, unknown>).newnuvo;
					if (typeof nv === "string" && nv.trim() && nv.trim().toLowerCase() !== "ask") return nv.trim();
				}
				if (typeof ent.name === "string" && ent.name.trim()) return ent.name.trim();
				if (typeof ent.bh === "string" && ent.bh.trim() && ent.bh.trim().toLowerCase() !== "ask") return ent.bh.trim();
				return wecomId;
			}
		} catch {
			return wecomId;
		}
	}
	const mapFile = process.env.DWS_ERP_WECOM_MAP || (script ? join(dirname(script), "..", "erp-wecom-map.json") : "");
	const raw = mapFile ? safeRead(mapFile) : "";
	if (raw) {
		try {
			const ent = JSON.parse(raw.replace(/^\uFEFF/, "")).by_wecom_id?.[wecomId];
			if (ent && typeof ent.bh === "string" && ent.bh) return ent.bh;
		} catch {
			/* 绑定表坏了就当没有，退回 userid */
		}
	}
	return wecomId;
}

/** 允许发出去的目录：两套导出目录 + 系统临时目录（+ 部署时追加的）。不存在的目录跳过。 */
function allowedRoots(): string[] {
	const erpScript = process.env.DWS_ERP_QUERY_SCRIPT || "";
	const candidates = [
		process.env.DWS_ERP_EXPORT_DIR || (erpScript ? join(dirname(erpScript), "..", "exports") : ""),
		process.env.DWS_QMS_EXPORT_DIR || "",
		tmpdir(),
		...(process.env.DWS_DELIVER_EXTRA_DIRS || "").split(";"),
	];
	const roots: string[] = [];
	for (const dir of candidates) {
		if (!dir || !existsSync(dir)) continue;
		try {
			const real = realpathSync(resolve(dir));
			if (!roots.includes(real)) roots.push(real);
		} catch {
			/* 读不到真实路径的目录不放行 */
		}
	}
	return roots;
}

function insideAny(file: string, roots: string[]): boolean {
	for (const root of roots) {
		const rel = relative(root, file);
		if (rel && !rel.startsWith("..") && !isAbsolute(rel)) return true;
	}
	return false;
}

const deliverFile = defineTool({
	name: "deliver_file",
	label: "发送文件",
	description:
		"把你生成的文件（图表 PNG/JPG、Excel、Word、HTML 等）以聊天文件消息发给当前联系人（企业微信或钉钉，按会话渠道自动选择）：" +
		"企业微信里图片直接显示、钉钉里图片按文件发，其它文件都作为附件。文件须放在导出目录（exports/…）或系统临时目录。" +
		"erp_query / qms_query 自己的导出会自动推送，不用再调本工具。",
	parameters: Type.Object(
		{
			path: Type.String({ description: "文件的绝对路径（.png/.jpg/.xlsx/.docx/.html…）" }),
			target: Type.Optional(Type.Union([Type.Literal("dm"), Type.Literal("group")], {
				description: "群聊中的发送目标：默认 dm（仅私聊发给发起人，防止敏感明细发到群里）；仅当发起人明确要求发到群里且不涉敏感明细时传 group。单聊中忽略。",
			})),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		const script = process.env.DWS_EXPORT_DELIVER_SCRIPT || "";
		const reply = (text: string) => ({ content: [{ type: "text" as const, text }], details: {} });
		const wecomId = contactId();
		if (!wecomId) return reply("没拿到当前联系人的会话信息，文件没有发送。");
		const file = resolve(String(params.path || ""));
		if (!existsSync(file) || !statSync(file).isFile()) {
			return reply(`文件不存在：${basename(file)}，没有发送。`);
		}
		// realpath 之后再比对目录，符号链接绕不过去。
		let real = file;
		try {
			real = realpathSync(file);
		} catch {
			/* 读不到真实路径就按原路径比对，下面自然不通过 */
		}
		if (!insideAny(real, allowedRoots())) {
			return reply("只能发送导出目录（exports/…）和系统临时目录里的文件，这个路径不在允许范围内，没有发送。");
		}
		if (statSync(file).size === 0) return reply(`文件是空的：${basename(file)}，没有发送。`);
		const dryRun = process.env.DWS_EXPORT_DELIVER_DRY_RUN === "1";
		const target = params.target === "group" ? "group" : "dm";
		const r = spawnSync(process.env.DWS_TASK_NODE || process.execPath,
			[script, "--file", file, "--user", wecomId, "--label", operatorLabel(wecomId), "--target", target, ...(dryRun ? ["--dry-run"] : [])],
			{ encoding: "utf8", timeout: 300_000, maxBuffer: 4 * 1024 * 1024 });
		const out = (r.stdout || "").trim();
		try {
			const res = JSON.parse(out.slice(out.indexOf("{"), out.lastIndexOf("}") + 1));
			if (res && typeof res.message === "string" && res.message) {
				const text = String(res.message).split(file).join(basename(file));
				// 带上 mode（pushed=已送达聊天 / share=转共享目录 / failed），模型据此决定能否说「已发附件」。
				return reply(res.mode ? `[${res.mode}] ${text}` : text);
			}
		} catch {
			/* 解析失败就走下面兜底 */
		}
		return reply(`发送 ${basename(file)} 没成功：${((r.stderr || "") + (r.stdout || "")).trim().slice(0, 300) || "推送脚本没有返回结果"}。`);
	},
});

export default (pi: ExtensionAPI) => {
	const script = process.env.DWS_EXPORT_DELIVER_SCRIPT || "";
	if (!script || !existsSync(script)) {
		process.stderr.write(`[deliver_file_tool] not registered: DWS_EXPORT_DELIVER_SCRIPT=${script || "(unset)"}\n`);
		return;
	}
	pi.registerTool(deliverFile);
};
