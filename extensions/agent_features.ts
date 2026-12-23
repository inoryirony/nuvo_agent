/**
 * 机器人热配置的 features 开关与公共辅助函数（供各扩展共享，消除重复粘贴）。
 * 提示词分片按 features 装配，工具侧按同一个开关拒绝——两边同一个来源，改配置即生效（按 mtime 重新读）。
 * 环境变量 DWS_AGENT_CONFIG 可换配置文件路径；文件缺失/损坏 → 全部按开（true）处理，不让配置故障变成机器人全停。
 */
import { spawnSync } from "node:child_process";
import { readFileSync, statSync } from "node:fs";
import { createConnection } from "node:net";

const DEFAULT_CONFIG = "D:/work/sksoft-erp/prompt/erp-agent-config.json";
const DEFAULT_PIPE_PATH = "\\\\.\\pipe\\erp-exec";
const DEFAULT_PIPE_TIMEOUT_MS = 12_000;
let cache: { mtime: number; features: Record<string, boolean> } | undefined;

export interface TaskContext {
	contactId: string;
	chatType: string;
}

export function features(): Record<string, boolean> {
	const file = process.env.DWS_AGENT_CONFIG || DEFAULT_CONFIG;
	try {
		const mtime = statSync(file).mtimeMs;
		if (cache && cache.mtime === mtime) return cache.features;
		const parsed = JSON.parse(readFileSync(file, "utf8")) as { features?: Record<string, unknown> };
		const next: Record<string, boolean> = {};
		for (const [k, v] of Object.entries(parsed?.features ?? {})) if (typeof v === "boolean") next[k] = v;
		cache = { mtime, features: next };
		return next;
	} catch {
		return {};
	}
}

/** 功能开关：配置没写的按开。 */
export function feature(name: string): boolean {
	const v = features()[name];
	return v === undefined ? true : v;
}

export function readUtf8NoBom(filePath: string): string {
	try {
		return readFileSync(filePath, "utf8").replace(/^\uFEFF/, "");
	} catch {
		return "";
	}
}

export function readTaskContext(): TaskContext {
	const file = process.env.DWS_TASK_CONTEXT_FILE;
	const raw = (file && readUtf8NoBom(file)) || (process.env.DWS_TASK_CONTEXT || "").replace(/^\uFEFF/, "");
	if (!raw) return { contactId: "", chatType: "" };
	try {
		const parsed = JSON.parse(raw) as Record<string, unknown>;
		let cid = String(parsed.contact_id || "").trim();
		if (cid.includes(":")) cid = cid.split(":", 2)[1].trim();
		const ct = String(parsed.chat_type || "").trim().toLowerCase();
		return { contactId: cid, chatType: ct };
	} catch {
		return { contactId: "", chatType: "" };
	}
}

export function cleanErpChildEnv(): NodeJS.ProcessEnv {
	const env: NodeJS.ProcessEnv = {};
	for (const [k, v] of Object.entries(process.env)) {
		if (/^ERP_/i.test(k)) continue;
		env[k] = v;
	}
	return env;
}

export function formatDecimal(n: number): string {
	const fixed = n.toFixed(4).replace(/\.?0+$/, "");
	return fixed || "0";
}

export function sqlLit(v: string): string {
	return "'" + v.replace(/'/g, "''") + "'";
}

export function sanitizeErpOutput(raw: string): string {
	return raw
		.replace(/\r\n/g, "\n")
		.replace(/[A-Za-z]:[\\/][^\s"'`]+/g, "[internal-path]")
		.replace(/\b(?:erp-bridge\.ps1|erp\.ps1|write-log\.jsonl|erp-wecom-map\.json)\b/gi, "[erp-channel]")
		.replace(
			/\b(?:jc_itemdata|kc_account_master|kc_account_detail|kc_kczz|cg_accept_account|cg_stock_master|cg_stock_detail|kc_warehouse|rs_dept|xt_yhqx|xt_rz|sc_gd_master|sc_gd_detail|sc_gd_bom)\b/gi,
			"ERP业务表",
		)
		.trim();
}

export function decodePsBuffer(buf: Buffer | null | undefined): string {
	if (!buf || buf.length === 0) return "";
	try {
		return new TextDecoder("utf-8", { fatal: true }).decode(buf);
	} catch {
		try {
			return new TextDecoder("gb18030").decode(buf);
		} catch {
			return buf.toString("utf8");
		}
	}
}

export function runErpPs(scriptPath: string, args: string[], timeoutMs: number): { status: number; output: string } {
	const res = spawnSync(
		"powershell",
		["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", scriptPath, ...args],
		{
			timeout: timeoutMs,
			maxBuffer: 2 * 1024 * 1024,
			windowsHide: true,
			env: cleanErpChildEnv(),
		},
	);
	const out = decodePsBuffer(res.stdout as Buffer);
	const err = decodePsBuffer(res.stderr as Buffer);
	const combined = [out.trim(), err.trim()].filter(Boolean).join("\n");
	if (res.error) return { status: -1, output: combined || String(res.error) };
	return { status: typeof res.status === "number" ? res.status : 1, output: combined };
}

export function queryErpPipe(
	db: string,
	sql: string,
	maxRows = 200,
	pipePath = DEFAULT_PIPE_PATH,
	timeoutMs = DEFAULT_PIPE_TIMEOUT_MS,
): Promise<{ ok: boolean; cols: string[]; rows: string[][]; error?: string }> {
	const payload =
		JSON.stringify({
			id: `pi-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
			jobs: [{ id: "j1", db, sql, max_rows: maxRows }],
		}) + "\n";

	const tryOnce = (): Promise<string> =>
		new Promise((resolve, reject) => {
			let settled = false;
			let buf = "";
			const sock = createConnection(pipePath);
			const timer = setTimeout(() => {
				if (!settled) {
					settled = true;
					sock.destroy();
					reject(new Error("ERP 查询通道超时"));
				}
			}, timeoutMs);

			sock.on("connect", () => sock.write(payload, "utf8"));
			sock.on("data", (chunk) => {
				buf += chunk.toString("utf8");
				const nl = buf.indexOf("\n");
				if (nl >= 0 && !settled) {
					settled = true;
					clearTimeout(timer);
					sock.end();
					resolve(buf.slice(0, nl));
				}
			});
			sock.on("error", (err) => {
				if (!settled) {
					settled = true;
					clearTimeout(timer);
					reject(err);
				}
			});
			sock.on("end", () => {
				if (!settled) {
					settled = true;
					clearTimeout(timer);
					if (buf.trim()) resolve(buf.trim());
					else reject(new Error("ERP 查询通道提前断开"));
				}
			});
		});

	return (async () => {
		let lastErr: unknown;
		for (let attempt = 0; attempt < 12; attempt++) {
			try {
				const raw = await tryOnce();
				const resp = JSON.parse(raw.replace(/^\uFEFF/, "")) as {
					ok?: boolean;
					error?: string;
					results?: Array<{ ok?: boolean; cols?: string[]; rows?: string[][]; error?: string }>;
				};
				const first = resp?.results?.[0];
				if (!first) return { ok: false, cols: [], rows: [], error: resp?.error || "空响应" };
				return {
					ok: first.ok === true,
					cols: Array.isArray(first.cols) ? first.cols : [],
					rows: Array.isArray(first.rows) ? first.rows : [],
					error: first.error,
				};
			} catch (err) {
				lastErr = err;
				await new Promise((r) => setTimeout(r, 80));
			}
		}
		return { ok: false, cols: [], rows: [], error: sanitizeErpOutput(String(lastErr || "ERP 查询通道暂不可用")) };
	})();
}
