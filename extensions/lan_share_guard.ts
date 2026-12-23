import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import * as fs from "node:fs";
import * as path from "node:path";

/**
 * Standalone fail-closed anti-bypass guard for LAN shared folders (`lan_share`).
 *
 * Only registers `pi.on("tool_call", ...)` — never registers a duplicate `lan_share` tool.
 * Blocks non-admins from directly accessing UNC paths, SMB commands, `lan-shares.json`,
 * `lan_share.py`, `LAN_SHARE_AUDIT_LOG`, `DWS_TASK_CONTEXT_FILE`, or configured share
 * directories via `bash`/`powershell`/`read`/`write`/`edit`/`grep`/`find`/`ls`.
 */

const DEFAULT_SCRIPT = "D:\\work\\lan-share\\lan_share.py";
const DEFAULT_CONFIG = "D:\\work\\lan-share\\lan-shares.json";
const PATH_TOOLS = new Set(["read", "write", "edit", "grep", "find", "ls"]);

interface TaskCtx {
	channel: string;
	bareId: string;
	ctxFile: string;
}

interface GuardConfig {
	loaded: boolean;
	admins: string[];
	sharePaths: string[];
}

let lastGoodGuard: GuardConfig | null = null;

function resolveScript(): string {
	const candidates = [process.env.DWS_LAN_SHARE_SCRIPT, DEFAULT_SCRIPT].filter(Boolean) as string[];
	for (const c of candidates) {
		if (fs.existsSync(c)) return c;
	}
	return "";
}

function resolveConfig(): string {
	const envCfg = (process.env.DWS_LAN_SHARE_CONFIG || "").trim();
	return envCfg || DEFAULT_CONFIG;
}

function normalizeChannel(raw: unknown): string {
	const ch = String(raw || "").trim().toLowerCase();
	if (ch === "dingtalk") return "dws";
	return ch;
}

function parseIdentity(rawId: unknown, rawChannel?: unknown): { channel: string; bareId: string } {
	let id = String(rawId || "").trim();
	let ch = normalizeChannel(rawChannel);
	const idx = id.indexOf(":");
	if (idx > 0) {
		const prefix = id.slice(0, idx).trim().toLowerCase();
		if (prefix === "dws" || prefix === "dingtalk" || prefix === "wecom") {
			const normPrefix = prefix === "dingtalk" ? "dws" : prefix;
			if (ch && ch !== normPrefix) {
				// Channel mismatch: fail closed by returning empty identity.
				return { channel: "", bareId: "" };
			}
			ch = normPrefix;
			id = id.slice(idx + 1).trim();
		}
	}
	if (!ch) ch = "dws";
	return { channel: ch, bareId: id };
}

function isBareIdAllowedForChannel(channel: string, bareId: string): boolean {
	if (!bareId) return false;
	const ch = normalizeChannel(channel);
	if (ch === "dws") return !bareId.startsWith("wob_");
	if (ch === "wecom") return bareId.startsWith("wob_");
	return false;
}

function matchesAdmin(admins: string[], channel: string, bareId: string): boolean {
	if (!channel || !bareId) return false;
	for (const rawEntry of admins) {
		const entry = rawEntry.trim();
		if (!entry) continue;
		const idx = entry.indexOf(":");
		if (idx > 0) {
			const prefix = entry.slice(0, idx).trim().toLowerCase();
			const rest = entry.slice(idx + 1).trim();
			const normPrefix = prefix === "dingtalk" ? "dws" : prefix;
			if (normPrefix === channel && rest === bareId) return true;
			continue;
		}
		if (entry === bareId && isBareIdAllowedForChannel(channel, bareId)) return true;
	}
	return false;
}

function readTaskContext(): TaskCtx {
	const ctxFile = (process.env.DWS_TASK_CONTEXT_FILE || "").trim();
	let raw = "";
	if (ctxFile && fs.existsSync(ctxFile)) {
		try {
			raw = fs.readFileSync(ctxFile, "utf8");
		} catch {
			raw = "";
		}
	}
	if (!raw) raw = process.env.DWS_TASK_CONTEXT || "";
	if (!raw) return { channel: "", bareId: "", ctxFile };
	try {
		const ctx = JSON.parse(raw);
		const rawId = ctx?.contact_id || ctx?.sender_id || ctx?.speaker_id || "";
		const { channel, bareId } = parseIdentity(rawId, ctx?.channel);
		return { channel, bareId, ctxFile };
	} catch {
		return { channel: "", bareId: "", ctxFile };
	}
}

function loadGuardConfig(): GuardConfig {
	const cfgPath = resolveConfig();
	try {
		const data = JSON.parse(fs.readFileSync(cfgPath, "utf8").replace(/^\uFEFF/, ""));
		const admins: string[] = [];
		for (const a of Array.isArray(data?.admins) ? data.admins : []) {
			const s = String(a || "").trim();
			if (s) admins.push(s);
		}
		const sharePaths: string[] = [];
		const shares = data?.shares && typeof data.shares === "object" ? data.shares : {};
		for (const sc of Object.values<any>(shares)) {
			const p = String(sc?.path || "").trim();
			if (p) sharePaths.push(p);
		}
		const next: GuardConfig = { loaded: true, admins, sharePaths };
		lastGoodGuard = next;
		return next;
	} catch (err: any) {
		// Fail-closed: reuse last good snapshot if available, otherwise return unloaded sentinel.
		if (lastGoodGuard) return lastGoodGuard;
		try {
			process.stderr.write(`[lan_share_guard] guard config load failed (fail-closed): ${err?.message || err}\n`);
		} catch {
			/* ignore stderr failure */
		}
		return { loaded: false, admins: [], sharePaths: [] };
	}
}

function parentDir(p: string): string {
	if (/^[a-zA-Z]:[\\/]|^\\\\/.test(p)) return path.win32.dirname(p);
	return path.dirname(p);
}

function normalizeWinPath(raw: string): string {
	let s = raw.trim().replace(/^["']|["']$/g, "");
	// Convert Git Bash /d/... style paths with posix normalization first (defeats /d/work/x/../lan-share).
	const m = s.match(/^\/([a-zA-Z])(\/.*)?$/);
	if (m) {
		const rest = path.posix.normalize(m[2] || "/");
		s = `${m[1].toUpperCase()}:${rest.replace(/\//g, "\\")}`;
	} else if (s.startsWith("\\\\?\\UNC\\")) {
		s = "\\\\" + s.slice(8).replace(/\//g, "\\");
	} else if (s.startsWith("\\\\?\\")) {
		s = s.slice(4).replace(/\//g, "\\");
	} else if (/^\\\\|^\/\//.test(s)) {
		s = s.replace(/\//g, "\\");
	} else if (/^[a-zA-Z]:/.test(s)) {
		s = path.win32.normalize(s.replace(/\//g, "\\"));
	} else {
		// On POSIX, resolve before converting slashes so `/var/...` isn't treated as a relative filename.
		try {
			s = path.resolve(s).replace(/\//g, "\\");
		} catch {
			s = s.replace(/\//g, "\\");
		}
	}
	if (s.startsWith("\\\\")) {
		return s.replace(/\\+$/, "").toLowerCase();
	}
	return path.win32.normalize(s).replace(/\\+$/, "").toLowerCase();
}

function hasNtfsAds(raw: string): boolean {
	const s = raw.trim().replace(/^["']|["']$/g, "").replace(/\//g, "\\");
	// Drive letter colon at index 1 (e.g. D:\...) is allowed; any other colon indicates ADS or scheme.
	const body = /^[a-zA-Z]:/.test(s) ? s.slice(2) : s;
	return body.includes(":");
}

function isUncPath(raw: string): boolean {
	const s = raw.trim().replace(/^["']|["']$/g, "");
	return /^(\\\\|\/\/)[^\s\\/"'`]+(\\|\/)[^\s\\/"'`]+/.test(s);
}

function protectedPrefixes(guard: GuardConfig, ctxFile: string): string[] {
	const out: string[] = [];
	const add = (p: string) => {
		if (!p) return;
		const norm = normalizeWinPath(p);
		if (norm && !out.includes(norm)) out.push(norm);
		try {
			const rp = fs.realpathSync.native ? fs.realpathSync.native(p) : fs.realpathSync(p);
			const rn = normalizeWinPath(rp);
			if (rn && !out.includes(rn)) out.push(rn);
		} catch {
			/* target may not exist on current host */
		}
	};
	const cfgPath = resolveConfig();
	add(cfgPath);
	add(parentDir(cfgPath));
	const scriptPath = resolveScript() || DEFAULT_SCRIPT;
	add(scriptPath);
	add(parentDir(scriptPath));
	const auditEnv = (process.env.LAN_SHARE_AUDIT_LOG || "").trim();
	if (auditEnv) add(auditEnv);
	if (ctxFile) {
		add(ctxFile);
		add(parentDir(ctxFile));
	}
	for (const sp of guard.sharePaths) add(sp);
	return out;
}

function candidateRealPaths(rawPath: string): string[] {
	const out: string[] = [];
	const norm = normalizeWinPath(rawPath);
	out.push(norm);
	// Resolve realpath for target and its parent directory to catch workspace symlinks/junctions.
	const tryReal = (p: string) => {
		try {
			const rp = fs.realpathSync.native ? fs.realpathSync.native(p) : fs.realpathSync(p);
			const rn = normalizeWinPath(rp);
			if (rn && !out.includes(rn)) out.push(rn);
		} catch {
			/* target may not exist */
		}
	};
	let winRaw = rawPath.trim().replace(/^["']|["']$/g, "");
	const m = winRaw.match(/^\/([a-zA-Z])(\/.*)?$/);
	if (m) winRaw = `${m[1].toUpperCase()}:${path.posix.normalize(m[2] || "/").replace(/\//g, "\\")}`;
	tryReal(winRaw);
	// Walk upward to the deepest existing ancestor so non-existent nested paths under a symlinked share are still caught.
	try {
		const isWinAbs = /^[a-zA-Z]:[\\/]|^\\\\/.test(winRaw);
		let cur = isWinAbs ? winRaw : path.resolve(winRaw);
		const suffix: string[] = [];
		for (let i = 0; i < 32; i++) {
			const parent = parentDir(cur);
			if (!parent || parent === cur) break;
			const base = isWinAbs ? path.win32.basename(cur) : path.basename(cur);
			suffix.unshift(base);
			cur = parent;
			try {
				const rp = fs.realpathSync.native ? fs.realpathSync.native(cur) : fs.realpathSync(cur);
				const joined = isWinAbs ? path.win32.join(rp, ...suffix) : path.join(rp, ...suffix);
				const rn = normalizeWinPath(joined);
				if (rn && !out.includes(rn)) out.push(rn);
				break;
			} catch {
				/* keep climbing */
			}
		}
	} catch {
		/* ignore resolve errors */
	}
	return out;
}

function pathMatchesProtected(rawPath: string, prefixes: string[]): boolean {
	if (!rawPath) return false;
	if (isUncPath(rawPath) || hasNtfsAds(rawPath)) return true;
	const cands = candidateRealPaths(rawPath);
	for (const cand of cands) {
		for (const pref of prefixes) {
			if (cand === pref || cand.startsWith(pref + "\\")) return true;
		}
	}
	return false;
}

function checkShellBypass(command: string, guard: GuardConfig, ctxFile: string): string | null {
	const cmd = command || "";
	if (!cmd.trim()) return null;

	// 1. Direct UNC path reference (supports Unicode hostnames, \\host\share or //host/share).
	const uncRe = /(?:^|[\s"'=(;])(?:\\\\|\/\/)[^\s\\/"'`;&|<>]+(?:\\|\/)[^\s\\/"'`;&|<>]+/u;
	if (uncRe.test(cmd)) {
		return "禁止通过 Shell/命令直接访问网上邻居 UNC 路径，请使用 `lan_share` 工具按授权目录查询。";
	}

	// 2. SMB mount / discovery / enumeration commands.
	const smbCmdRe = /\b(?:net\s+(?:use|view|share)|New-SmbMapping|Get-SmbShare|New-PSDrive|Push-Location\s+\\\\|cmdkey)\b/i;
	if (smbCmdRe.test(cmd)) {
		return "禁止在 Shell 中枚举、挂载或操作局域网 SMB 共享，请使用 `lan_share` 工具。";
	}

	// 3. Direct access to lan-share config, script, audit log, or Pulsar task context file.
	if (
		/(?:lan-shares\.json|lan_share\.py|lan-share-audit|LAN_SHARE_AUDIT_LOG|task-context\.json|DWS_TASK_CONTEXT|DWS_LAN_SHARE_)/i.test(
			cmd,
		)
	) {
		return "禁止直接读取或修改网上邻居权限配置、审计日志或会话身份上下文，请使用 `lan_share` 工具。";
	}

	// 4. Direct access to configured share paths, audit log, or context directory (Windows or Git Bash forms).
	const lowerCmd = cmd.toLowerCase();
	const cmdSlash = lowerCmd.replace(/\\/g, "/");
	for (const pref of protectedPrefixes(guard, ctxFile)) {
		if (!pref) continue;
		const prefSlash = pref.replace(/\\/g, "/");
		if (lowerCmd.includes(pref) || cmdSlash.includes(prefSlash)) {
			return "禁止通过 Shell 绕过权限管控直接访问受控目录，请使用 `lan_share` 工具。";
		}
		const dm = pref.match(/^([a-z]):\\(.*)$/);
		if (dm) {
			const bashForm = `/${dm[1]}/${dm[2].replace(/\\/g, "/")}`;
			if (cmdSlash.includes(bashForm)) {
				return "禁止通过 Shell 绕过权限管控直接访问受控目录，请使用 `lan_share` 工具。";
			}
		}
	}
	return null;
}

function extractCandidatePaths(input: Record<string, any>): string[] {
	const out: string[] = [];
	for (const key of ["path", "file_path", "filePath", "dir", "directory", "cwd", "target"]) {
		const v = input[key];
		if (typeof v === "string" && v.trim()) out.push(v.trim());
	}
	return out;
}

const registeredGuardPis = new WeakSet<object>();

export default function lanShareGuardExtension(pi: ExtensionAPI) {
	if (pi && typeof pi === "object") {
		if (registeredGuardPis.has(pi)) return;
		registeredGuardPis.add(pi);
	}
	pi.on("tool_call", async (event: any) => {
		const name = String(event?.toolName || "").toLowerCase();
		const input = (event?.input || {}) as Record<string, any>;
		const ctx = readTaskContext();
		const guard = loadGuardConfig();

		// Only verified admins (when guard config loaded cleanly) bypass the shell/path LAN guard.
		if (guard.loaded && matchesAdmin(guard.admins, ctx.channel, ctx.bareId)) {
			return undefined;
		}

		if (name === "bash" || name === "powershell") {
			const cmd = String(input.command || input.cmd || "");
			const reason = checkShellBypass(cmd, guard, ctx.ctxFile);
			if (reason) return { block: true, reason };
		}

		if (PATH_TOOLS.has(name)) {
			const prefixes = protectedPrefixes(guard, ctx.ctxFile);
			for (const p of extractCandidatePaths(input)) {
				if (pathMatchesProtected(p, prefixes)) {
					return {
						block: true,
						reason: "禁止绕过 `lan_share` 直接访问网上邻居路径、受控共享目录、权限配置文件或会话上下文。",
					};
				}
			}
		}
		return undefined;
	});
}
