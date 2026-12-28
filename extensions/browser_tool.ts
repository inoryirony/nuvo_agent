/**
 * 罗孚侧轨道 A 浏览器扩展（Patchright 持久化有头浏览器 + 结构化直取）。
 *
 * - 引擎：Patchright（Chromium/Edge 内核，去除 CDP 泄露），全程有头模式，挂载固定本地 user_data_dir。
 * - 自动按需拉起本机持久化守护进程 track_a_daemon.py（127.0.0.1:18924），跨工具调用和跨会话保持登录态。
 * - 5 个聚焦工具：
 *   1. browser_open     打开页面/切 profile/把窗口带到前台供人工登录
 *   2. browser_snapshot 获取简化交互 DOM（@eN 引用）+ 表格概览 + 带编号标注的截图（喂给 dsv4f 决策）
 *   3. browser_act      点击/输入/按键/下拉/翻页/滚动/切换标签页，并回报新截获的 API 与下载文件
 *   4. browser_extract  零 OCR 误差直取 DOM 表格（HTML table / AntD / ElementUI / ARIA grid）、文本、链接或 JS 求值，可选直接导出 CSV/JSON
 *   5. browser_network  查看/提取拦截到的 XHR/Fetch JSON 响应（支持落盘大响应）与下载目录文件
 *
 * 本扩展不纳入 Pulsar 主仓库，仅部署于罗孚宿主机 D:\work\erp-pilot\。
 */
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { join } from "node:path";

// Keep imports runtime-agnostic so this extension works in both
// @earendil-works/pi-coding-agent (pi-fork) and @mariozechner/pi-coding-agent (global pi).
type TextPart = { type: "text"; text: string };
type ImagePart = { type: "image"; data: string; mimeType: string };
type ToolResult = { content: (TextPart | ImagePart)[]; details?: Record<string, unknown>; isError?: boolean };

interface MinimalExtensionAPI {
	registerTool(def: Record<string, unknown>): void;
	on(event: string, handler: (...args: any[]) => unknown): unknown;
}

const BROWSER_DIR = process.env.NUVO_BROWSER_DIR || "D:\\work\\erp-pilot\\browser";
const DAEMON_PYTHON = process.env.NUVO_BROWSER_PYTHON || join(BROWSER_DIR, ".venv", "Scripts", "python.exe");
const DAEMON_SCRIPT = process.env.NUVO_BROWSER_DAEMON || join(BROWSER_DIR, "track_a_daemon.py");
const DAEMON_HOST = process.env.NUVO_BROWSER_HOST || "127.0.0.1";
const DAEMON_PORT = Number(process.env.NUVO_BROWSER_PORT || "18924");
const BASE_URL = `http://${DAEMON_HOST}:${DAEMON_PORT}`;

async function sleep(ms: number): Promise<void> {
	await new Promise((r) => setTimeout(r, ms));
}

async function isDaemonAlive(): Promise<boolean> {
	try {
		const res = await fetch(`${BASE_URL}/health`, { signal: AbortSignal.timeout(1500) });
		return res.ok;
	} catch {
		return false;
	}
}

// /extract mode=eval 的 args 透传能力位。老版本守护进程会静默把 args 传成 null，
// 让 agent 的脚本拿到 null 却不报错 —— 这里主动探测，避免静默错误。
const REQUIRED_EVAL_ARGS = 2;
let evalArgsSupport = -1; // -1 未探测，0 不支持，2 支持

const REQUIRED_WEB_SECRETS = 1;
let webSecretsSupport = -1;

async function ensureDaemonCapabilities(): Promise<Record<string, unknown>> {
	await ensureDaemon();
	try {
		const res = await fetch(`${BASE_URL}/health`, { signal: AbortSignal.timeout(3000) });
		const health = (await res.json()) as Record<string, unknown>;
		evalArgsSupport = Number(health.eval_args ?? 0);
		webSecretsSupport = Number(health.web_secrets_supported ?? 0);
		return health;
	} catch (e) {
		const msg = e instanceof Error ? e.message : String(e);
		throw new Error("无法读取 Track A /health: " + msg);
	}
}

async function ensureEvalArgsSupport(): Promise<void> {
	if (evalArgsSupport === REQUIRED_EVAL_ARGS) return;
	await ensureDaemonCapabilities();
	if (evalArgsSupport < REQUIRED_EVAL_ARGS) {
		throw new Error(
			`Track A 守护进程过旧（eval_args=${evalArgsSupport}），无法透传 args。请重启守护进程以加载新版 ${DAEMON_SCRIPT}（taskkill /F /PID <pid> 后会自动重拉）。`,
		);
	}
}

async function ensureWebSecretsSupport(): Promise<void> {
	if (webSecretsSupport >= REQUIRED_WEB_SECRETS) return;
	await ensureDaemonCapabilities();
	if (webSecretsSupport < REQUIRED_WEB_SECRETS) {
		throw new Error(
			`Track A 守护进程过旧（web_secrets_supported=${webSecretsSupport}），不支持 list_secrets/fill_secret。请重启守护进程以加载新版 ${DAEMON_SCRIPT}。`,
		);
	}
}

async function ensureDaemon(): Promise<void> {
	if (await isDaemonAlive()) return;
	if (!existsSync(DAEMON_PYTHON)) {
		throw new Error(`Track A Python 不存在: ${DAEMON_PYTHON}`);
	}
	if (!existsSync(DAEMON_SCRIPT)) {
		throw new Error(`Track A 守护脚本不存在: ${DAEMON_SCRIPT}`);
	}

	const child = spawn(DAEMON_PYTHON, ["-X", "utf8", DAEMON_SCRIPT], {
		cwd: BROWSER_DIR,
		detached: true,
		stdio: "ignore",
		windowsHide: true,
		env: {
			...process.env,
			PYTHONUTF8: "1",
			NUVO_BROWSER_DIR: BROWSER_DIR,
			NUVO_BROWSER_HOST: DAEMON_HOST,
			NUVO_BROWSER_PORT: String(DAEMON_PORT),
		},
	});
	child.unref();

	for (let i = 0; i < 40; i++) {
		await sleep(250);
		if (await isDaemonAlive()) return;
	}
	throw new Error(`Track A 浏览器守护进程启动超时（${BASE_URL}）`);
}

async function daemonPost(path: string, body: Record<string, unknown>, timeoutMs = 45000): Promise<Record<string, unknown>> {
	await ensureDaemon();
	const res = await fetch(`${BASE_URL}${path}`, {
		method: "POST",
		headers: { "Content-Type": "application/json" },
		body: JSON.stringify(body),
		signal: AbortSignal.timeout(timeoutMs),
	});
	const data = (await res.json()) as Record<string, unknown>;
	if (!res.ok || data.ok === false) {
		throw new Error(String(data.error || `HTTP ${res.status}`));
	}
	return data;
}

// @FMT_PATCHED@
// Normalise daemon payload shapes: /captcha probe returns candidate_* at top level,
// /captcha image|fill|submit|click embed the probe result under data.probe,
// /ocr returns chars at top level with char_count.
const CAPTCHA_HOW: Record<string, string> = {
	palette: '按纸色与字形色做色距掩码，抠成白底黑字的纯字形，干扰线和彩色噪点已清掉',
	gradient: '纸色有渐变，按每行中位色做前景分离，抠成白底黑字',
	"local-median": '纸色不均匀，按局部中位色做前景分离，抠成白底黑字',
	otsu: '字形是抗锯齿灰阶，用 Otsu 亮度分割抠成白底黑字',
};

function formatCaptchaResult(data: Record<string, unknown>): ToolResult {
	const content: (TextPart | ImagePart)[] = [];
	const lines: string[] = [];
	const meta = data as Record<string, unknown>;
	const flatProbe = (meta.probe as Record<string, unknown> | undefined) || meta;
	const dimgs = (flatProbe.candidate_images as Array<Record<string, unknown>> | undefined) || [];
	const dinps = (flatProbe.candidate_inputs as Array<Record<string, unknown>> | undefined) || [];
	const sends = (flatProbe.send_buttons as Array<Record<string, unknown>> | undefined) || [];
	
	const head: string[] = [];
	head.push(`URL: ${meta.url || ""}`);
	if (meta.title) head.push(`Title: ${meta.title}`);
	if (meta.action || meta.captcha_action) head.push(`action: ${meta.action || meta.captcha_action}`);
	
	if (dinps.length) {
		head.push("验证码候选输入框（用 selector 直接定位，或交给 probe 自动挑选）：");
		for (const item of dinps) {
			const id = item.id ? `#${item.id}` : item.name ? `input[name='${item.name}']` : "(无 id/name，请用 snapshot 取 @eN)";
			head.push(`  - ${id} | placeholder=${item.placeholder || ""} maxlength=${item.maxlength || ""} hint=${item.hint} label=${item.label}`);
		}
	}
	if (dimgs.length) {
		head.push("验证码图片候选（selector 优先用 #id）：");
		for (const g of dimgs) {
			head.push(`  - ${g.id ? "#" + g.id : g.cls || g.tag} ${g.w}x${g.h} score=${g.score} src=${String(g.src || "").slice(0, 90)}`);
		}
	}
	if (sends.length) {
		head.push("短信发送按钮：");
		for (const s of sends) head.push(`  - ${s.text} ${s.id ? "#" + s.id : ""}`);
	}
	
	if (typeof meta.code === "string" && meta.code) head.push(`读到的验证码: ${meta.code}`);
	if (meta.elapsed_ms) head.push(`等待耗时: ${meta.elapsed_ms}ms`);
	if (meta.filled !== undefined) head.push(`已填入: ${meta.filled}`);
	if (meta.submitted !== undefined) head.push(`已提交: ${meta.submitted}`);
	if (meta.selector) head.push(`命中输入框: ${meta.selector}`);
	if (meta.saved_path) head.push(`已落盘: ${meta.saved_path}`);
	if (meta.char_count !== undefined) head.push(`切分出字符数: ${meta.char_count}`);
	if (meta.error) head.push(`error: ${meta.error}`);
	if (meta.text_excerpt) head.push(`页面文本: ${String(meta.text_excerpt).slice(0, 600)}`);
	lines.push(...head);
	
	const img = String(meta.image_png_b64 || "");
	if (img) {
		const maskW = Number(meta.mask_width || 0), maskH = Number(meta.mask_height || 0);
		const dims = maskW && maskH ? `${maskW}x${maskH}（原图 ${meta.width}x${meta.height}）` : `${meta.width}x${meta.height}`;
		const how = CAPTCHA_HOW[String(meta.extraction || "")] || "已抠成白底黑字的纯字形";
		const inks = ((meta.glyph_colours as string[] | undefined) || []).join(',');
		const parts: string[] = [];
		if (meta.background) parts.push(`纸色 ${meta.background}`);
		if (inks) parts.push(`字形色 ${inks}`);
		parts.push(`${meta.ink_pixels || 0} 个墨点`);
		lines.push(`验证码图 ${dims}：${how}（${parts.join('，')}）`);
		lines.push(`看图直接读字，然后调 browser_captcha(action="fill", code=<读出的大写字母数字>) 填回页面；不确定就 action="click" 换一张重来。`);
		if (meta.ocr_vote) lines.push(`参考：ddddocr 猜的是 ${String(meta.ocr_vote)}（字体粘连时经常错，以你看到的为准）。`);
		content.push({ type: "text", text: lines.join("\n") });
		content.push({ type: "image", data: img, mimeType: "image/png" });
		return { content, details: { ok: meta.ok !== false, width: meta.width, height: meta.height, selector: meta.selector } };
	}
	
	const chars = (meta.chars as Array<Record<string, unknown>> | undefined) || [];
	if (chars.length) {
		lines.push(`已切成 ${chars.length} 个字块，逐字识别后按 index 拼回完整验证码：`);
		content.push({ type: "text", text: lines.join("\n") });
		for (const c of chars) {
			content.push({ type: "text", text: `-- char index ${c.index} (x ${c.x0}-${c.x1})` });
			content.push({ type: "image", data: String(c.png_b64 || ""), mimeType: "image/png" });
		}
		return { content, details: { ok: meta.ok !== false, char_count: chars.length } };
	}
	
	content.push({ type: "text", text: lines.join("\n") });
	return { content, details: { ok: meta.ok !== false } };
}

function formatSnapshotResult(data: Record<string, unknown>, headerPrefix = ""): ToolResult {
	const lines: string[] = [];
	if (headerPrefix) lines.push(headerPrefix);
	lines.push(`URL: ${data.url || ""}`);
	lines.push(`Title: ${data.title || ""}`);
	lines.push(`Profile: ${data.profile || "default"} (${data.profile_dir || ""}) | Engine: ${data.channel || "msedge"}`);

	const tabs = (data.tabs as Array<Record<string, unknown>> | undefined) || [];
	if (tabs.length > 1) {
		lines.push(
			"Tabs: " +
				tabs.map((t) => `[${t.index}${t.active ? "*" : ""}] ${String(t.title || t.url || "").slice(0, 40)}`).join(" | "),
		);
	}

	const vp = data.viewport as Record<string, unknown> | undefined;
	if (vp) {
		lines.push(`Viewport: ${vp.width}x${vp.height}, scrollY=${vp.scrollY}/${vp.scrollHeight}`);
	}

	const tables = (data.tables as Array<Record<string, unknown>> | undefined) || [];
	if (tables.length) {
		lines.push(`\n检测到 ${tables.length} 个结构化表格（请优先用 browser_extract(mode="tables") 直接提取，零 OCR 误差）：`);
		for (const t of tables.slice(0, 10)) {
			lines.push(`  - [${t.kind} #${t.index}] rows=${t.rows}${t.cols ? ` cols=${t.cols}` : ""} | ${t.preview || ""}`);
		}
	}

	const newApis = (data.new_api_responses as Array<Record<string, unknown>> | undefined) || [];
	if (newApis.length) {
		lines.push(`\n本次操作新拦截 ${newApis.length} 条接口响应（可用 browser_network(action="get", id=...) 直取原始 JSON）：`);
		for (const a of newApis.slice(-8)) {
			lines.push(`  - #${a.id} ${a.method} ${a.status} (${a.size}B) ${a.url}`);
		}
	} else if (Number(data.recent_api_count || 0) > 0) {
		lines.push(`已累计拦截接口响应: ${data.recent_api_count} 条（可用 browser_network 查看）`);
	}

	const newDls = (data.new_downloads as Array<Record<string, unknown>> | undefined) || [];
	if (newDls.length) {
		lines.push(`\n本次操作新下载文件：`);
		for (const d of newDls) {
			lines.push(`  - ${d.filename}: ${d.path || d.error} (${d.size || 0}B)`);
		}
	}

	const elements = (data.elements as Array<Record<string, unknown>> | undefined) || [];
	lines.push(`\n可交互元素（共 ${elements.length} 个，截图红标数字与 @eN 一一对应）：`);
	for (const el of elements) {
		const parts: string[] = [`${el.ref} [${el.tag}]`];
		if (el.text) parts.push(`"${el.text}"`);
		if (el.placeholder) parts.push(`placeholder="${el.placeholder}"`);
		if (el.value) parts.push(`value="${el.value}"`);
		if (el.href && !String(el.href).startsWith("javascript:")) parts.push(`-> ${el.href}`);
		lines.push("  " + parts.join(" "));
	}

	const excerpt = String(data.text_excerpt || "").trim();
	if (excerpt) {
		lines.push(`\n页面文本摘要：\n${excerpt.slice(0, 2500)}`);
	}

	const content: (TextPart | ImagePart)[] = [{ type: "text", text: lines.join("\n") }];
	const b64 = data.screenshot_jpeg_b64;
	if (typeof b64 === "string" && b64.length > 0) {
		content.push({ type: "image", data: b64, mimeType: "image/jpeg" });
	}

	return {
		content,
		details: {
			url: data.url,
			title: data.title,
			profile: data.profile,
			element_count: elements.length,
			table_count: tables.length,
		},
	};
}

function errResult(msg: string): ToolResult {
	return { content: [{ type: "text", text: `browser error: ${msg}` }], isError: true };
}

export default function nuvoTrackABrowserExtension(pi: MinimalExtensionAPI): void {
	pi.registerTool({
		name: "browser_open",
		label: "轨道A：打开持久化浏览器页面",
		description:
			"轨道 A（80% 常规网页与登录后价格表）：启动或复用常驻于宿主机 Session 1 的持久化有头 Patchright 浏览器（127.0.0.1:18924 跨轮保活不关窗，固定本地 user_data_dir 保留 Cookie 与会话），打开目标 URL 并返回简化交互 DOM（@eN）与页面截图。" +
			"遇登录页先用 browser_act(action='list_secrets') 检查本机是否已录入 DPAPI 网站凭证；已录入则用 browser_act(action='fill_secret', ...) 按 origin 校验安全回填（严禁向用户索要明文密码）。" +
			"若目标页出现图形验证码或短信验证码，直接用 browser_captcha 自己识别并填写，不要停下来等人工登录：" +
			"image 取图后自己看图识别，fill 写回，识别失败就 click 换一张重试，短信码用 action='sms' 轮询页面读出，然后照常继续取数。" +
			"登录成功后 Cookie 持久保留在同一 profile，后续直接复用。" +
			"只有需要真人转发短信、U 盾或扫码确认这类物理动作时才请人工介入。" +
			"遇到强 WAF/瑞数/证书控件弹窗时改用轨道 B（先 tool_search('computer') 加载 Windows 原生 Computer Use 工具）。",
		parameters: {
			type: "object",
			additionalProperties: false,
			properties: {
				url: { type: "string", description: "要打开的网址（可省略，仅激活当前窗口并截图）" },
				profile: { type: "string", description: "持久化 Profile 名称，默认 'default'（按站点隔离登录态时可传自定义名）" },
				new_tab: { type: "boolean", description: "是否新建标签页打开，默认 false" },
				include_screenshot: { type: "boolean", description: "是否附带标注截图供视觉决策，默认 true" },
				close_browser: { type: "boolean", description: "设为 true 时安全关闭浏览器并落盘保存 Cookie，默认 false" },
			},
		},
		async execute(_toolCallId: string, params: Record<string, unknown>): Promise<ToolResult> {
			try {
				if (params.close_browser) {
					await daemonPost("/close", { shutdown: false });
					return { content: [{ type: "text", text: "已关闭轨道 A 浏览器并保存持久化 Profile 状态。" }] };
				}
				const data = await daemonPost("/open", params);
				return formatSnapshotResult(data, "【轨道 A 持久化有头浏览器已就绪】");
			} catch (e) {
				return errResult(e instanceof Error ? e.message : String(e));
			}
		},
	});

	pi.registerTool({
		name: "browser_snapshot",
		label: "轨道A：获取简化 DOM 与截图",
		description:
			"读取当前轨道 A 页面的简化可交互 DOM（分配 @e1..@eN 引用）、表格概览、文本摘要与可选编号标注截图，供决定筛选/翻页/点击动作。",
		parameters: {
			type: "object",
			additionalProperties: false,
			properties: {
				tab_index: { type: "integer", description: "可选标签页序号（从 0 开始）" },
				include_screenshot: { type: "boolean", description: "是否附带标注截图，默认 true" },
				annotate: { type: "boolean", description: "是否在截图上叠加红底数字序号，默认 true" },
				max_elements: { type: "integer", description: "最多返回可交互元素数，默认 120" },
			},
		},
		async execute(_toolCallId: string, params: Record<string, unknown>): Promise<ToolResult> {
			try {
				const data = await daemonPost("/snapshot", params);
				return formatSnapshotResult(data);
			} catch (e) {
				return errResult(e instanceof Error ? e.message : String(e));
			}
		},
	});

	pi.registerTool({
		name: "browser_act",
		label: "轨道A：执行网页交互动作",
		description:
			"在轨道 A 有头浏览器中执行单步动作：click / dblclick / hover / fill / type / press / select / scroll / wait / back / reload / new_tab / switch_tab / close_tab / eval / list_secrets / fill_secret。" +
			"优先使用最近一次 snapshot 返回的 @eN 引用定位元素；list_secrets 仅返回本机 DPAPI 网站凭证元数据（不含密码，不附带 DOM/截图）；" +
			"fill_secret 在页面顶层 frame 对 origin（协议+域名+端口）与运行时 input.type 原子校验后直接填入用户名或密码（避免密码意外进模型上下文；注意页面本身仍受不可信文本边界约束）。" +
			"普通交互动作执行后自动返回最新简化 DOM、截图以及新截获的 API 响应与下载文件。",
		parameters: {
			type: "object",
			additionalProperties: false,
			required: ["action"],
			properties: {
				action: {
					type: "string",
					enum: [
						"click",
						"dblclick",
						"hover",
						"fill",
						"type",
						"press",
						"select",
						"scroll",
						"wait",
						"back",
						"reload",
						"new_tab",
						"switch_tab",
						"close_tab",
						"eval",
						"list_secrets",
						"fill_secret",
					],
					description: "动作类型",
				},
				ref: { type: "string", description: "元素引用（如 '@e12'，优先使用）" },
				selector: { type: "string", description: "可选 CSS 选择器（无 ref 时使用）" },
				text: { type: "string", description: "可选按可见文本匹配元素" },
				value: { type: "string", description: "fill/type 输入内容、select 选项文本、或 new_tab 的 URL" },
				key: { type: "string", description: "press 按键名，如 'Enter'、'Escape'、'Control+a'" },
				secret_name: { type: "string", description: "action='fill_secret' 时的凭证短名（如 'arena'，仅 [a-z0-9_-]）" },
				secret_field: {
					type: "string",
					enum: ["password", "username"],
					description: "action='fill_secret' 时填充字段，默认 'password'（仅允许写入对应 DOM 输入框类型）",
				},
				auto_submit: { type: "boolean", description: "action='fill_secret' 填充后是否自动提交（password 默认 true，username 默认 false）" },
				submit_ref: { type: "string", description: "action='fill_secret' 可选提交按钮引用（如 '@e8'）" },
				submit_selector: { type: "string", description: "action='fill_secret' 可选提交按钮 CSS 选择器" },
				submit_text: { type: "string", description: "action='fill_secret' 可选提交按钮可见文本" },
				delta_y: { type: "integer", description: "scroll 纵向滚动像素（正数向下，负数向上），默认 600" },
				wait_ms: { type: "integer", description: "动作后等待毫秒数，默认 800" },
				tab_index: { type: "integer", description: "可选标签页序号" },
				include_screenshot: { type: "boolean", description: "是否附带动作后截图，默认 true" },
			},
		},
		async execute(_toolCallId: string, params: Record<string, unknown>): Promise<ToolResult> {
			try {
				if (params.action === "list_secrets" || params.action === "fill_secret") {
					await ensureWebSecretsSupport();
				}
				const data = await daemonPost("/act", params);
				if (params.action === "list_secrets") {
					if (!Array.isArray(data.secrets)) {
						throw new Error("invalid /act list_secrets response: missing secrets array");
					}
					const items = data.secrets as Array<Record<string, unknown>>;
					const lines =
						items.length === 0
							? ["本机暂无已录入的 DPAPI 网站凭证。如需自动重登，请在 AI 主机桌面运行 D:\\work\\erp-pilot\\scripts\\enroll-web-cred.cmd。"]
							: [
									`【本机已录入 DPAPI 网站凭证：${items.length} 条（不含明文密码）】`,
									...items.map((s) => {
										const origin = String(s.origin || "");
										const allowed = Array.isArray(s.allowed_origins)
											? s.allowed_origins.map((x) => String(x || "")).filter((x) => x && x !== origin)
											: [];
										const extra = allowed.length > 0 ? ` | allowed=${allowed.join(",")}` : "";
										const updated = s.updated_at ? ` | updated=${String(s.updated_at)}` : "";
										return `- ${String(s.name || "")} | origin=${origin}${extra} | user=${String(s.username_hint || "")} | dpapi=${s.has_dpapi ? "ok" : "missing"}${updated}`;
									}),
								];
					return { content: [{ type: "text", text: lines.join("\n") }], details: { count: items.length, ok: true } };
				}
				if (params.action === "fill_secret") {
					return formatSnapshotResult(data, "【安全凭证填充完成】");
				}
				return formatSnapshotResult(data, `【动作完成: ${String(params.action)}】`);
			} catch (e) {
				return errResult(e instanceof Error ? e.message : String(e));
			}
		},
	});

	pi.registerTool({
		name: "browser_extract",
		label: "轨道A：零误差结构化直取数据",
		description:
			"直接从轨道 A 页面 DOM 提取结构化数据（严禁靠看截图手抄价格表！）：" +
			"mode='tables' 自动解析 HTML <table> / AntDesign / ElementUI / VXE / ARIA 表格并可一键导出 CSV/JSON；" +
			"mode='text' 提取正文；mode='links' 提取链接；mode='eval' 执行只读 JS 表达式提取页面数据对象。",
		parameters: {
			type: "object",
			additionalProperties: false,
			properties: {
				mode: {
					type: "string",
					enum: ["tables", "text", "links", "eval"],
					description: "提取模式，默认 'tables'",
				},
				selector: { type: "string", description: "可选限定范围的 CSS 选择器" },
				js: { type: "string", description: "mode='eval' 时的 JS 表达式（如 '() => window.__INITIAL_STATE__'）" },
				max_rows: { type: "integer", description: "tables 模式每张表最多提取行数，默认 500" },
				save_to_file: {
					type: "string",
					description: "可选导出文件名（如 'prices_page1.csv' 或 'prices.json'），保存到 D:\\work\\erp-pilot\\browser\\downloads\\",
				},
				tab_index: { type: "integer", description: "可选标签页序号" },
			},
		},
		async execute(_toolCallId: string, params: Record<string, unknown>): Promise<ToolResult> {
			try {
				const data = await daemonPost("/extract", params);
				const jsonText = JSON.stringify(data, null, 2);
				const maxChars = 28000;
				const text =
					jsonText.length > maxChars
						? jsonText.slice(0, maxChars) +
							`\n...(已截断，总长 ${jsonText.length} 字符；请传 save_to_file 落盘后用 Python/openpyxl 读取完整数据)`
						: jsonText;
				return { content: [{ type: "text", text }], details: { mode: data.mode, saved_path: data.saved_path } };
			} catch (e) {
				return errResult(e instanceof Error ? e.message : String(e));
			}
		},
	});

	pi.registerTool({
		name: "browser_network",
		label: "轨道A：读取拦截的接口响应与下载文件",
		description:
			"查看或直取轨道 A 自动拦截的 XHR/Fetch 接口响应（零 OCR 误差，直接拿后端价格/列表 JSON），或查看已触发的导出下载文件列表。" +
			"支持 save_to_file 把大 JSON 原样落盘到 D:\\work\\erp-pilot\\browser\\downloads\\ 后用 Python 精确解析。",
		parameters: {
			type: "object",
			additionalProperties: false,
			required: ["action"],
			properties: {
				action: {
					type: "string",
					enum: ["list", "get", "clear", "downloads"],
					description: "list=列出拦截响应摘要；get=按 id 或 url_contains 取完整响应体；downloads=查看下载目录文件；clear=清空缓存",
				},
				id: { type: "integer", description: "action='get' 时的响应序号" },
				url_contains: { type: "string", description: "按 URL 子串过滤（如 'price'、'quote'、'list'）" },
				save_to_file: { type: "string", description: "action='get' 时可选保存到下载目录的文件名（如 'api_prices.json'）" },
				limit: { type: "integer", description: "action='list' 最多返回条数，默认 30" },
			},
		},
		async execute(_toolCallId: string, params: Record<string, unknown>): Promise<ToolResult> {
			try {
				const data = await daemonPost("/network", params);
				return { content: [{ type: "text", text: JSON.stringify(data, null, 2) }] };
			} catch (e) {
				return errResult(e instanceof Error ? e.message : String(e));
			}
		},
	});
	pi.registerTool({
		name: "browser_captcha",
		label: "轨道A：自己识别并填写图形/短信验证码",
		description:
			"验证码由 Agent 自己处理，不需要人工介入：" +
			"action='probe' 自动定位页面上的验证码输入框、验证码图片、换一张与发送短信按钮；" +
			"action='image' 把验证码图片裁出来、放大数倍并灰度化后以图片返回，由你自己看图识别出字符；" +
			"action='ocr' 用列投影把图切成单字并逐字返回图片，多字难辨时逐字识别；" +
			"action='fill' 把你识别出的 code 写入验证码输入框（auto_submit=true 或 action='submit' 会顺势提交）；" +
			"action='sms' 轮询页面等待短信验证码文本出现并读出数字（pattern 默认 \\d{4,8}）；" +
			"action='click' 点换一张并返回新图。" +
			"识别失败就换一张再识，不要停下来问人工，也不要因为需要验证码就放弃取数。",
		parameters: {
			type: "object",
			additionalProperties: false,
			required: ["action"],
			properties: {
				action: {
					type: "string",
					enum: ["probe", "image", "ocr", "fill", "submit", "sms", "click"],
					description: "probe=定位元素；image/ocr=取出验证码图片；fill/submit=写入并可选提交；sms=等待并读取短信验证码；click=换一张",
				},
				code: { type: "string", description: "fill/submit 时由你识别出的验证码字符（如 \"A7X9\" 或短信码）" },
				selector: { type: "string", description: "验证码输入框或图片的 CSS 选择器；省略时自动用 probe 推断" },
				image_selector: { type: "string", description: "验证码图片选择器，省略时自动推断" },
				submit_selector: { type: "string", description: "提交按钮选择器；省略时对输入框回车提交" },
				auto_submit: { type: "boolean", description: "fill 后是否自动提交，默认 false" },
				scale: { type: "integer", description: "图片放大倍数，默认 3（小图看不清时用 5）" },
				threshold: { type: "integer", description: "二值化阈值 0-255，0 表示不二值化，默认 0" },
				grayscale: { type: "boolean", description: "是否灰度化，默认 true" },
				timeout_ms: { type: "integer", description: "sms 等待超时毫秒，默认 30000" },
				pattern: { type: "string", description: "sms 提取验证码的正则，默认 \\d{4,8}" },
				interval_ms: { type: "integer", description: "sms 轮询间隔毫秒，默认 1000" },
				profile: { type: "string", description: "持久化 Profile 名称，默认沿用当前" },
				tab_index: { type: "integer", description: "可选标签页序号" },
				include_screenshot: { type: "boolean", description: "fill/submit 后是否附带截图，默认 true" },
			},
		},
		async execute(_toolCallId: string, params: Record<string, unknown>): Promise<ToolResult> {
			try {
				const body = { ...params };
				if (!body.tab_index && body.tab_index !== 0) body.tab_index = 0;
				const timeout = Number(params.timeout_ms || 0) > 0 ? Number(params.timeout_ms) + 20000 : 90000;
				const data = await daemonPost("/captcha", body, timeout);
				return formatCaptchaResult(data);
			} catch (e) {
				return errResult(e instanceof Error ? e.message : String(e));
			}
		},
	});

	pi.registerTool({
		name: "browser_ocr",
		label: "轨道A：验证码图逐字切分",
		description:
			"把验证码图片（页面上的或已落盘的 PNG base64）按列投影切成单字，逐字返回放大后的图片，供你自己逐字识别再拼成完整验证码。" +
			"图形码字距粘连、整体识别不稳定时优先用本工具。",
		parameters: {
			type: "object",
			additionalProperties: false,
			properties: {
				selector: { type: "string", description: "页面验证码图片选择器，省略时自动推断" },
				image_b64: { type: "string", description: "可选：直接给 PNG base64（可含 data: 前缀），不给则从当前页面抓" },
				profile: { type: "string", description: "持久化 Profile 名称" },
				tab_index: { type: "integer", description: "可选标签页序号" },
			},
		},
		async execute(_toolCallId: string, params: Record<string, unknown>): Promise<ToolResult> {
			try {
				const data = await daemonPost("/ocr", params, 60000);
				return formatCaptchaResult(data);
			} catch (e) {
				return errResult(e instanceof Error ? e.message : String(e));
			}
		},
	});
	pi.registerTool({
		name: "browser_script",
		label: "轨道A：在页面里跑你自己写的 JS 脚本",
		description:
			"把一段 JS 送进轨道 A 当前页面主世界执行，用来完成整条业务链（填条件 → 触发查询 → 轮询结果 → 循环翻页 → 收全量），不用 browser_act 一步步点。" +
			"写法：js 是一个函数源码字符串，形如 'async (args) => { ... return {...} }'；args 原样传入。" +
			"返回值会序列化回给你；超大结果请传 save_to_file 落盘到 downloads/ 再用 Python 解析。" +
			"要点：①表单要同时写可见框与隐藏域；②优先调页面自己的查询函数（getInfo/doSearch），别自己拼带签名的 URL；" +
			"③禁固定 sleep，一律轮询行数与分页文本；④翻页后元素失效，每页重新查 DOM。" +
			"若脚本抛 412/403、title 变『访问受限』、或 elements=0 且 tables=0，说明已被风控拦截，按 page-query skill 的阶梯切 computer use。",
		parameters: {
			type: "object",
			additionalProperties: false,
			required: ["js"],
			properties: {
				js: { type: "string", description: "函数源码字符串，如 'async (args) => { ... }'；也可以是普通表达式" },
				args: { type: "object", description: "传给函数的参数对象（可选，原样 JSON 传入）" },
				save_to_file: { type: "string", description: "可选：把返回值落盘到 downloads/ 的文件名（.json/.txt）" },
				timeout_ms: { type: "integer", description: "整体超时毫秒，默认 90000；多页翻页请调大" },
				tab_index: { type: "integer", description: "可选标签页序号" },
				profile: { type: "string", description: "可选持久化 Profile 名称" },
			},
		},
		async execute(_toolCallId: string, params: Record<string, unknown>): Promise<ToolResult> {
			try {
				const src = String(params.js || "").trim();
				if (!src) return errResult("js 不能为空");
				const isFn =
					src.startsWith("async") ||
					src.startsWith("function") ||
					/^\(?[\w$,\s]*\)?\s*=>/.test(src) ||
					/^\(?[\w$,\s]*\)?\s*\{/.test(src);
				// 函数源码原样交给守护进程，由 page.evaluate(js, args) 以 args 调用。
				// 不要在这里包一层 (async () => {...})()：页面内的导航会销毁执行上下文，
				// 自制 iframe 轮询会让浏览器一直停在“加载中”，都不如原生 evaluate 干净。
				if (isFn) await ensureEvalArgsSupport();
				const data = await daemonPost(
					"/extract",
					{
						mode: "eval",
						js: src,
						args: isFn ? (params.args ?? null) : undefined,
						save_to_file: params.save_to_file,
						tab_index: params.tab_index,
						profile: params.profile,
					},
					Number(params.timeout_ms || 90000),
				);
				const result = data.result ?? data;
				if (result && typeof result === "object" && (result as Record<string, unknown>).__page_navigated__) {
					const nav = result as Record<string, unknown>;
					return {
						content: [{
							type: "text",
							text: [
								"【页面已跳转，脚本被中止】这是页面真跳转导致的约定行为，不是错误。",
								"当前页: " + String(nav.url || "") + " ｜ 标题: " + String(nav.title || ""),
								"下一步任选其一：① 用 browser_script 在新页面上再跑一次取数；② 用 browser_open 打开下一页 URL 后继续；③ 用 browser_extract mode=tables 直接取当前页表格。",
							].join(String.fromCharCode(10)),
						}],
						details: { ok: true, navigated: true, url: nav.url, title: nav.title },
					};
				}
				const jsonText = JSON.stringify(result, null, 2);
				const maxChars = 28000;
				const head: string[] = [];
				if (data.saved_path) head.push("已落盘: " + String(data.saved_path));
				head.push("脚本返回长度: " + jsonText.length + " 字符");
				if (jsonText.length > maxChars) head.push("（对话内截断至 " + maxChars + " 字符，完整内容读落盘文件）");
				return {
					content: [{ type: "text", text: head.join(" | ") + "\n\n" + jsonText.slice(0, maxChars) }],
					details: { saved_path: data.saved_path, ok: true },
				};
			} catch (e) {
				const msg = e instanceof Error ? e.message : String(e);
				const blocked = /412|403|405|Precondition Failed|Forbidden|access denied|访问受限/i.test(msg);
				return errResult(
					(blocked
						? "【判定：已被风控拦截】先按 page-query skill 第 3 节换入口/换 profile，仍失败则加载 blocked-query-fallback skill 用 computer use 取数。原始错误: "
						: "") + msg,
				);
			}
		},
	});
	// 4) 把随轨道 A 一起部署的 skills/ 目录注册给 Pi（page-query / computer-use-fallback）
	try {
		const dir = join(BROWSER_DIR, "..", "agent-home", "skills");
		if (existsSync(dir)) {
			pi.on("resources_discover", async () => ({ skillPaths: [dir] }));
		}
	} catch (err) {
		process.stderr.write(
			"[browser_tool] skill registration failed: " + (err instanceof Error ? err.message : String(err)) + "\n",
		);
	}
}
