/**
 * shell_guard 扩展：给内置的 bash / powershell 工具加三道硬限制（只靠提示词管不住的那种）。
 *   1. 超时。pi 的内置 shell 工具不写 timeout 就完全没有超时（参数说明原文 "no default timeout"），
 *      一条跑不完的命令会让这个会话一直挂着，同一个人的后续消息全被堵住
 *      （2026-11-27 两条 `find / …` 分别挂了 90 分钟和 80 分钟）。这里没写的补上默认值、写大了的压到上限；
 *      超时后 pi 自己用 taskkill /T /F 结束整棵进程树。
 *   2. 全盘搜索。`find / …`、`grep -r … /`、`ls -R /`、`Get-ChildItem C:\ -Recurse`、`dir C:\ /s`
 *      这类不限定目录的搜索直接拦下，并告诉模型该去哪里找——这台机器有网络盘，全盘搜索搜不完。
 *   3. ERP 命令硬限制。规则不在本文件，在 D:/work/sksoft-erp/prompt/guard-command.mjs（读同一目录的
 *      erp-agent-config.json），与桌面会话的 PreToolUse 钩子是同一套：禁 exec/login/grant 等动词、禁 ERP_* 环境变量、
 *      禁点保护操作员的会话、命令里的 --wecom-id / -WecomId / -SessionFile / 收件人必须就是当前联系人
 *      （联系人来自服务注入的 DWS_TASK_CONTEXT，LLM 改不了）。规则文件缺失时 fail-closed 拒绝执行命令。
 *
 * 挂载：config.json 里 agents.pi-worker.options.extensions 加上本文件绝对路径。
 * 环境变量：
 *   DWS_SHELL_DEFAULT_TIMEOUT  没写 timeout 时用的秒数（缺省 180）
 *   DWS_SHELL_MAX_TIMEOUT      timeout 上限秒数（缺省 600）
 */
import { isToolCallEventType, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { readTaskContext } from "./_task_context";

const DEFAULT_TIMEOUT = seconds("DWS_SHELL_DEFAULT_TIMEOUT", 180);
const MAX_TIMEOUT = seconds("DWS_SHELL_MAX_TIMEOUT", 600);
const GUARD_SCRIPT = process.env.DWS_AGENT_GUARD || "D:/work/sksoft-erp/prompt/guard-command.mjs";
const WECOM_MAP = process.env.DWS_ERP_WECOM_MAP || "D:/work/sksoft-erp/erp-wecom-map.json";

interface ShellInput {
	command: string;
	timeout?: number;
}

/** 根目录：/ 、/d 、/d/ （Git Bash 的盘符挂载点）、//server */
const ROOT = /^(?:\/|\/[a-z]\/?|\/\/[^/]+\/?)$/i;
/** Windows 盘符根单独成一个词：C:\ 或 C: */
const WIN_ROOT = /(?:^|[\s("'=,])[A-Za-z]:\\?(?=$|[\s)'",;])/m;

function seconds(name: string, fallback: number): number {
	const n = Number(process.env[name]);
	return Number.isFinite(n) && n > 0 ? n : fallback;
}

function note(text: string): void {
	process.stderr.write(`[shell_guard] ${text}\n`);
}

function head(command: string): string {
	return command.trim().replace(/\s+/g, " ").slice(0, 120);
}

function stripQuotes(word: string): string {
	return word.replace(/^["']|["']$/g, "");
}

/** 按空白切词，带引号的词保持完整 */
function words(text: string): string[] {
	return text.match(/"[^"]*"|'[^']*'|[^\s]+/g) ?? [];
}

/** `find` 的路径写在第一个表达式词（-x、(、!）之前 */
function findRoots(command: string): string[] {
	const roots: string[] = [];
	for (const m of command.matchAll(/(?:^|[\s;&|(`])find\s+([^\n]*)/g)) {
		for (const word of words(m[1])) {
			if (/^[-(!]/.test(word)) break;
			if (ROOT.test(stripQuotes(word))) roots.push(stripQuotes(word));
		}
	}
	return roots;
}

/** `grep -r 选项 模式 路径…`：模式之后才是路径 */
function grepRoots(command: string): string[] {
	const roots: string[] = [];
	for (const m of command.matchAll(/(?:^|[\s;&|(`])grep\s+-[A-Za-z]*[rR][A-Za-z]*\s+([^\n]*)/g)) {
		let patternSeen = false;
		for (const word of words(m[1])) {
			if (word.startsWith("-")) continue;
			if (!patternSeen) {
				patternSeen = true;
				continue;
			}
			if (ROOT.test(stripQuotes(word))) roots.push(stripQuotes(word));
		}
	}
	return roots;
}

/** `ls -R /`、`ls --recursive /` */
function lsRoots(command: string): string[] {
	const roots: string[] = [];
	for (const m of command.matchAll(/(?:^|[\s;&|(`])ls\s+(?:[^\n]*?\s)?-(?:[A-Za-z]*[rR][A-Za-z]*|--recursive)\s+([^\n]*)/g)) {
		for (const word of words(m[1])) {
			if (word.startsWith("-")) continue;
			if (ROOT.test(stripQuotes(word))) roots.push(stripQuotes(word));
		}
	}
	return roots;
}

/** 返回命中的说明；不是全盘搜索返回空串 */
function wholeDiskSearch(command: string): string {
	const roots = [...findRoots(command), ...grepRoots(command), ...lsRoots(command)];
	if (roots.length) return `在 ${[...new Set(roots)].join("、")} 下递归搜索`;
	// dir /s 的搜索根就是它后面的路径：盘符根后面直接跟通配符或结束，才算全盘
	if (/(?:^|[\s&|;(`])dir\s+(?:[^\n]*\s)?\/s\b/i.test(command) && /(?:^|[\s"'=,(])[A-Za-z]:\\(?=$|[\s)'",;*?])/.test(command)) {
		return "从盘符根目录 dir /s";
	}
	if (/\b(?:Get-ChildItem|gci|childitem)\b[^\n]*-recurse/i.test(command) && WIN_ROOT.test(command)) {
		return "从盘符根目录 Get-ChildItem -Recurse";
	}
	return "";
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

function resolvePermissionsFile(): string {
	if (Object.hasOwn(process.env, "NUVO_PERMISSIONS_FILE")) return (process.env.NUVO_PERMISSIONS_FILE || "").trim();
	if (Object.hasOwn(process.env, "DWS_PERMISSIONS_FILE")) return (process.env.DWS_PERMISSIONS_FILE || "").trim();
	const sibling = join(dirname(WECOM_MAP), "..", "erp-pilot", "permissions.json");
	return existsSync(sibling) ? sibling : "";
}

function lookupBhFromPermissions(wecomId: string): { found: boolean; bh: string } {
	const permFile = resolvePermissionsFile();
	if (!permFile || !existsSync(permFile)) return { found: false, bh: "" };
	const raw = safeRead(permFile).replace(/^\uFEFF/, "");
	if (!raw) return { found: true, bh: "" };
	try {
		const identities = JSON.parse(raw)?.identities;
		if (!identities || typeof identities !== "object" || Array.isArray(identities)) return { found: true, bh: "" };
		const cands = permIdCandidates(wecomId);
		const hits: unknown[] = [];
		for (const pval of Object.values(identities)) {
			const ids = Array.isArray(pval) ? pval : (pval && typeof pval === "object" && Array.isArray((pval as { ids?: unknown }).ids) ? (pval as { ids: unknown[] }).ids : null);
			if (ids && ids.some((i) => typeof i === "string" && cands.has(i.trim()))) hits.push(pval);
		}
		if (hits.length > 1) return { found: true, bh: "" };
		if (hits.length === 1 && hits[0] && typeof hits[0] === "object" && !Array.isArray(hits[0])) {
			const rawErp = (hits[0] as { accounts?: { erp?: unknown } }).accounts?.erp;
			if (typeof rawErp === "string") {
				const v = rawErp.trim();
				return { found: true, bh: v && v.toLowerCase() !== "ask" ? v : "" };
			}
			if (rawErp && typeof rawErp === "object" && !Array.isArray(rawErp)) {
				const nv = (rawErp as Record<string, unknown>).newnuvo;
				const v = typeof nv === "string" ? nv.trim() : "";
				return { found: true, bh: v && v.toLowerCase() !== "ask" ? v : "" };
			}
			return { found: true, bh: "" };
		}
	} catch {
		return { found: true, bh: "" };
	}
	return { found: false, bh: "" };
}

/** 当前联系人的聊天账号 userid（服务注入的会话上下文，LLM 改不了）→ 优先查 permissions.json，
 *  未命中再回退 erp-wecom-map.json；conversation_id（钉钉会话）给 guard-command 的群消息收件人核对用 */
function sessionIdentity(): { wecom_id: string; bh: string; conversation_id?: string } | null {
	const { rawContactId: wecomId, conversationId } = readTaskContext();
	if (!wecomId) return null;
	const perm = lookupBhFromPermissions(wecomId);
	let bh = perm.bh;
	if (!perm.found) {
		try {
			bh = String(JSON.parse(safeRead(WECOM_MAP).replace(/^\uFEFF/, "")).by_wecom_id?.[wecomId]?.bh || "");
		} catch {
			/* 绑定表坏了就只按企微账号核对 */
		}
	}
	return conversationId ? { wecom_id: wecomId, bh, conversation_id: conversationId } : { wecom_id: wecomId, bh };
}

/** ERP 命令硬限制：返回命中的说明；仅规则校验通过时返回空串，规则脚本缺失或异常时 fail-closed 拒绝执行 */
function erpGuard(command: string): string {
	if (!existsSync(GUARD_SCRIPT)) {
		note(`erp guard missing: ${GUARD_SCRIPT}`);
		return `安全守卫脚本缺失（${GUARD_SCRIPT}），已拒绝执行该命令`;
	}
	const r = spawnSync(process.execPath, [GUARD_SCRIPT], {
		input: JSON.stringify({ command, identity: sessionIdentity() }),
		encoding: "utf8",
		timeout: 5000,
	});
	if (r.status !== 0 || !r.stdout) {
		note(`erp guard error status=${r.status} err=${String(r.stderr || "").slice(0, 120)}`);
		return "安全守卫校验异常，已拒绝执行该命令";
	}
	try {
		const out = JSON.parse(r.stdout) as { ok?: boolean; reason?: string };
		return out && typeof out === "object" && out.ok === true ? "" : String(out?.reason || "不在机器人可执行的命令范围内");
	} catch {
		note(`erp guard invalid json stdout=${String(r.stdout || "").slice(0, 120)}`);
		return "安全守卫返回格式异常，已拒绝执行该命令";
	}
}

function guard(input: ShellInput): { block: true; reason: string } | undefined {
	const command = String(input.command ?? "");
	const why = erpGuard(command);
	if (why) {
		note(`blocked (erp guard): ${head(command)}`);
		return { block: true, reason: `已拦下，没有执行：${why}` };
	}
	const what = wholeDiskSearch(command);
	if (what) {
		note(`blocked (${what}): ${head(command)}`);
		return {
			block: true,
			reason:
				`已拦下，没有执行：这条命令要在整个盘里找（${what}），这台机器有网络盘，搜到超时也搜不完。` +
				"请改成在具体目录里找：ERP 导出文件在 D:/work/sksoft-erp/exports/ 下按联系人分的目录里，" +
				"质量系统导出在 D:/work/kustom-qms/exports/<姓名>/，脚本和临时文件多半在当前工作目录或系统临时目录；" +
				"别的会话生成的文件找不到，就按需求重新生成一份。",
		};
	}
	let next = input.timeout;
	if (typeof next !== "number" || !(next > 0)) next = DEFAULT_TIMEOUT;
	else if (next > MAX_TIMEOUT) next = MAX_TIMEOUT;
	if (next !== input.timeout) {
		note(`timeout ${input.timeout ?? "(none)"} -> ${next}s: ${head(command)}`);
		input.timeout = next;
	}
	return undefined;
}

export default (pi: ExtensionAPI) => {
	pi.on("tool_call", (event) => {
		if (isToolCallEventType("bash", event)) return guard(event.input);
		if (isToolCallEventType("powershell", event)) return guard(event.input);
		return undefined;
	});
};
