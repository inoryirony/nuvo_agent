/**
 * Nuvo Track B: Windows 原生 Computer Use 桥接扩展（严格管理员门控，fail-closed）。
 *
 * 1. 安全门控（代码强制，不依赖提示词）：
 *    - 仅当当前会话身份（DWS_TASK_CONTEXT_FILE / DWS_TASK_CONTEXT 中的 contact_id）
 *      在 erp-agent-config.json 的 admin.{dingtalk_ids,wecom_ids} 或 aide-settings.json 的 owner_ids 中时，
 *      才注册 computer_*、tool_search 与 desktop_clipboard_read；
 *    - 非管理员会话（以及上下文缺失/配置异常时）一律 fail-closed 不注册上述工具，
 *      并挂载 tool_call 兜底拦阻。
 * 2. 加载本地安装的 alexshpunt/pi-agent-computer-use（内含 Windows 原生 cua-driver.exe / UIA）。
 * 3. Pulsar 启动 pi 时带 `-ne` 会跳过内置 tool-search 扩展；此处显式注册并默认激活官方 `tool_search`，
 *    让模型在需要轨道 B（强 WAF / 瑞数 / 证书弹窗 / 客户端窗口）时按需搜索并加载 `computer_*` 工具，
 *    常规轮次不占额外工具 schema token。
 * 4. 额外注册只读 `desktop_clipboard_read` 工具：配合 Ctrl+A / Ctrl+C 防幻觉取数（禁看图手抄价格表）。
 */
import { Type } from "@earendil-works/pi-ai";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { spawnSync } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import computerUseExtension from "../vendor/pi-agent-computer-use/src/index.ts";
import { createToolSearchToolDefinition } from "../node_modules/@earendil-works/pi-coding-agent/dist/extensions/tool-search/tool.js";

const DOWNLOADS_DIR =
	process.env.NUVO_BROWSER_DOWNLOADS_DIR || "D:\\work\\erp-pilot\\browser\\downloads";
const DEFAULT_ERP_CONFIG = "D:/work/sksoft-erp/prompt/erp-agent-config.json";
const DEFAULT_AIDE_SETTINGS = "D:/work/erp-pilot/aide-settings.json";

function readUtf8NoBom(filePath: string): string {
	try {
		return readFileSync(filePath, "utf8").replace(/^\uFEFF/, "");
	} catch {
		return "";
	}
}

function readContactId(): string {
	const file = process.env.DWS_TASK_CONTEXT_FILE;
	const raw = (file && readUtf8NoBom(file)) || (process.env.DWS_TASK_CONTEXT || "").replace(/^\uFEFF/, "");
	if (!raw) return "";
	try {
		const parsed = JSON.parse(raw) as Record<string, unknown>;
		let cid = String(parsed.contact_id || "").trim();
		if (cid.includes(":")) cid = cid.split(":", 2)[1].trim();
		return cid;
	} catch {
		return "";
	}
}

function loadAdminIds(): Set<string> {
	const ids = new Set<string>();
	const addList = (arr: unknown) => {
		if (!Array.isArray(arr)) return;
		for (const v of arr) {
			const s = String(v || "").trim();
			if (s) ids.add(s);
		}
	};
	try {
		const cfgPath = process.env.DWS_AGENT_CONFIG || DEFAULT_ERP_CONFIG;
		const parsed = JSON.parse(readUtf8NoBom(cfgPath) || "{}") as Record<string, any>;
		addList(parsed?.admin?.dingtalk_ids);
		addList(parsed?.admin?.wecom_ids);
	} catch {
		// fail-closed if unreadable
	}
	try {
		const settingsPath = process.env.AIDE_SETTINGS_PATH || DEFAULT_AIDE_SETTINGS;
		const parsed = JSON.parse(readUtf8NoBom(settingsPath) || "{}") as Record<string, any>;
		addList(parsed?.owner_ids);
		const single = String(parsed?.owner_id || "").trim();
		if (single) ids.add(single);
	} catch {
		// ignore optional fallback
	}
	return ids;
}

function isAdminCaller(): boolean {
	const cid = readContactId();
	if (!cid) return false;
	return loadAdminIds().has(cid);
}

function sanitizeFilename(raw: string, fallback: string): string {
	const cleaned = raw.trim().replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^[._-]+|[._-]+$/g, "");
	return (cleaned || fallback).slice(0, 64);
}

const desktopClipboardRead = defineTool({
	name: "desktop_clipboard_read",
	label: "读取系统剪贴板",
	description:
		"【轨道 B 防幻觉取数｜仅管理员】读取 Windows 系统剪贴板中的纯文本（如在正常浏览器价格表区域执行 Ctrl+A / Ctrl+C 或点击页面复制按钮后的表格数据），避免多模态模型看截图手抄数字。可选直接保存到下载目录供 Python 解析。",
	parameters: Type.Object(
		{
			save_to_file: Type.Optional(
				Type.String({ description: "可选：把剪贴板完整纯文本保存到下载目录的文件名（如 clipboard_table.txt 或 .tsv）" }),
			),
			max_chars: Type.Optional(Type.Integer({ description: "返回给对话的最大字符数，默认 30000" })),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		if (!isAdminCaller()) {
			return {
				isError: true,
				content: [{ type: "text", text: "已拦下：desktop_clipboard_read 仅限管理员会话使用。" }],
			};
		}
		const res = spawnSync(
			"powershell",
			[
				"-NoProfile",
				"-Command",
				"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-Clipboard -Raw -ErrorAction SilentlyContinue",
			],
			{ encoding: "utf8", timeout: 10000, windowsHide: true },
		);
		if (res.error) {
			return {
				isError: true,
				content: [{ type: "text", text: `读取剪贴板失败: ${res.error.message}` }],
			};
		}
		const text = res.stdout || "";
		if (!text.trim()) {
			return {
				content: [{ type: "text", text: "系统剪贴板当前为空（或不是文本内容）。请先在目标表格区域执行 Ctrl+A / Ctrl+C 或点击导出按钮。" }],
			};
		}
		let savedPath = "";
		if (params.save_to_file) {
			mkdirSync(DOWNLOADS_DIR, { recursive: true });
			const fname = sanitizeFilename(params.save_to_file, "clipboard.txt");
			savedPath = join(DOWNLOADS_DIR, fname);
			writeFileSync(savedPath, text, "utf8");
		}
		const limit = params.max_chars ?? 30000;
		const header = [
			`剪贴板字符数: ${text.length}`,
			savedPath ? `已落盘: ${savedPath}` : "",
			text.length > limit ? `（对话返回已截断至前 ${limit} 字符，完整文本请用 save_to_file 保存后解析）` : "",
		]
			.filter(Boolean)
			.join(" | ");
		return {
			content: [{ type: "text", text: `${header}\n\n${text.slice(0, limit)}` }],
		};
	},
});

export default function (pi: ExtensionAPI): void {
	// 0) 严格管理员门控（fail-closed）：非管理员会话绝不暴露宿主机桌面控制与剪贴板读取工具
	if (!isAdminCaller()) {
		pi.on("tool_call", async (event: any) => {
			const name = String(event?.toolName || "");
			if (name.startsWith("computer_") || name === "desktop_clipboard_read") {
				return { block: true, reason: `已拦下：${name} 仅限管理员会话使用。` };
			}
			return undefined;
		});
		return;
	}

	// 1) 挂载 Windows 原生 Computer Use（alexshpunt/pi-agent-computer-use）
	computerUseExtension(pi);

	// 2) 在 -ne 模式下显式补挂官方 tool_search 并默认激活，确保模型能发现并激活 deferred 的 computer_* 工具
	try {
		pi.registerTool({ ...createToolSearchToolDefinition({ tools: pi as any }), defaultActive: true } as any);
	} catch (err) {
		process.stderr.write(`[computer_use_nuvo] register tool_search failed: ${err instanceof Error ? err.message : String(err)}\n`);
	}

	pi.on("session_start", () => {
		try {
			const all = new Set(pi.getAllTools().map((t) => t.name));
			if (!all.has("tool_search")) return;
			const active = pi.getActiveTools();
			if (!active.includes("tool_search")) {
				pi.setActiveTools([...active, "tool_search"]);
			}
		} catch {
			// ignore if runtime doesn't expose setActiveTools
		}
	});

	// 3) 挂载防幻觉剪贴板直读工具
	pi.registerTool(desktopClipboardRead);

	// 4) 运行期二次门控复核（防环境变更或越权调用）
	pi.on("tool_call", async (event: any) => {
		const name = String(event?.toolName || "");
		if ((name.startsWith("computer_") || name === "desktop_clipboard_read") && !isAdminCaller()) {
			return { block: true, reason: `已拦下：${name} 仅限管理员会话使用。` };
		}
		return undefined;
	});
}
