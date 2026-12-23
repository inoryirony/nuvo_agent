/**
 * DeepSeek Search & Fetch API 联网搜索扩展（只读）。
 * - web_search: POST https://api.deepseek.com/v1/tools/search
 * - web_fetch:  POST https://api.deepseek.com/v1/tools/fetch
 *
 * 鉴权：复用环境变量 DEEPSEEK_API_KEY（已由 pilot-env.json 与 pulsar-config.json 透传）。
 */
import { Type } from "@earendil-works/pi-ai";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";

const SEARCH_URL = "https://api.deepseek.com/v1/tools/search";
const FETCH_URL = "https://api.deepseek.com/v1/tools/fetch";

interface SearchResultItem {
	title?: string;
	site_name?: string;
	date?: string;
	url?: string;
	summary?: string;
	content?: string;
}

function getApiKey(): string {
	return (process.env.DEEPSEEK_API_KEY || "").trim();
}

function isPrivateOrLocalHost(hostname: string): boolean {
	const host = hostname.trim().toLowerCase().replace(/^\[|\]$/g, "");
	if (!host) return true;
	if (host === "localhost" || host === "::1" || host === "0.0.0.0") return true;
	if (host.endsWith(".local") || host.endsWith(".internal") || host.endsWith(".localhost")) return true;
	if (host.startsWith("fe80:") || host.startsWith("fc") || host.startsWith("fd")) return true;
	const ipv4 = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
	if (ipv4) {
		const [a, b] = [Number(ipv4[1]), Number(ipv4[2])];
		if (a === 127 || a === 10 || a === 0) return true;
		if (a === 169 && b === 254) return true;
		if (a === 192 && b === 168) return true;
		if (a === 172 && b >= 16 && b <= 31) return true;
		if (a === 100 && b >= 64 && b <= 127) return true;
	}
	return false;
}

function formatDate(raw?: string): string {
	if (!raw) return "";
	const m = String(raw).match(/^(\d{4}-\d{2}-\d{2})/);
	return m ? m[1] : String(raw).slice(0, 10);
}

const webSearch = defineTool({
	name: "web_search",
	label: "联网搜索",
	description:
		"使用 DeepSeek 官方搜索接口查询公开网页信息（法规政策、软件版本、厂商动态、行业行情等）。" +
		"搜索词只写外部公开事项，禁止包含客户名、采购价、供应商、BOM 等公司内部数据；内部业务数据一律走 erp_query/qms_query/policy_query/ickey_query。",
	parameters: Type.Object(
		{
			query: Type.String({
				description: "搜索关键词（1-128字），只写外部公开事项，禁止包含客户名/采购价/BOM等公司内部数据",
			}),
			count: Type.Optional(Type.Integer({ description: "返回条数，默认 8，范围 1-20" })),
			need_content: Type.Optional(Type.Boolean({ description: "是否返回较长网页正文片段，默认 false" })),
			ori_question: Type.Optional(Type.String({ description: "可选原始问题，辅助搜索排序" })),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		const key = getApiKey();
		if (!key) {
			return {
				content: [{ type: "text" as const, text: "web_search 不可用：未配置 DEEPSEEK_API_KEY。" }],
				details: {},
			};
		}
		const p = params as Record<string, unknown>;
		const rawQuery = String(p.query || "").trim();
		if (!rawQuery) {
			return {
				content: [{ type: "text" as const, text: "搜索关键词不能为空。" }],
				details: {},
			};
		}
		const query = rawQuery.slice(0, 128);
		const rawCount = typeof p.count === "number" && Number.isFinite(p.count) ? Math.trunc(p.count) : 8;
		const count = Math.min(20, Math.max(1, rawCount));
		const needContent = Boolean(p.need_content);

		const body: Record<string, unknown> = {
			query,
			count,
			need_content: needContent,
		};
		if (typeof p.ori_question === "string" && p.ori_question.trim()) {
			body.ori_question = p.ori_question.trim().slice(0, 300);
		}

		try {
			const res = await fetch(SEARCH_URL, {
				method: "POST",
				headers: {
					Authorization: `Bearer ${key}`,
					"Content-Type": "application/json",
				},
				body: JSON.stringify(body),
				signal: AbortSignal.timeout(20_000),
			});
			const text = await res.text();
			if (!res.ok) {
				return {
					content: [{ type: "text" as const, text: `联网搜索失败（HTTP ${res.status}）：${text.slice(0, 300)}` }],
					details: {},
				};
			}
			let parsed: { results?: SearchResultItem[] } = {};
			try {
				parsed = JSON.parse(text) as { results?: SearchResultItem[] };
			} catch {
				return {
					content: [{ type: "text" as const, text: `联网搜索返回解析失败：${text.slice(0, 300)}` }],
					details: {},
				};
			}
			const results = Array.isArray(parsed.results) ? parsed.results : [];
			if (results.length === 0) {
				return {
					content: [{ type: "text" as const, text: "未搜索到相关公开网页结果。" }],
					details: {},
				};
			}
			const lines = results.map((item, idx) => {
				const title = String(item.title || item.url || "无标题").replace(/\s+/g, " ").trim();
				const url = String(item.url || "").trim();
				const site = String(item.site_name || "").trim();
				const d = formatDate(item.date);
				const meta = [site, d].filter(Boolean).join(" | ");
				const snippetSource =
					needContent && item.content ? String(item.content) : String(item.summary || item.content || "");
				const snippet = snippetSource.replace(/\s+/g, " ").trim().slice(0, needContent ? 600 : 350);
				const head = url ? `${idx + 1}. [${title}](${url})` : `${idx + 1}. ${title}`;
				return `${head}${meta ? ` — ${meta}` : ""}${snippet ? `\n   ${snippet}` : ""}`;
			});
			return {
				content: [{ type: "text" as const, text: lines.join("\n\n") }],
				details: {},
			};
		} catch (err: unknown) {
			const msg = err instanceof Error ? err.message : String(err);
			return {
				content: [{ type: "text" as const, text: `联网搜索请求异常：${msg.slice(0, 300)}` }],
				details: {},
			};
		}
	},
});

const webFetch = defineTool({
	name: "web_fetch",
	label: "读取公开网页",
	description: "使用 DeepSeek Fetch 接口读取指定公开网页的正文内容（仅支持公网 http/https URL）。",
	parameters: Type.Object(
		{
			url: Type.String({ description: "要读取正文的公开网页 URL（仅支持 http/https）" }),
			max_chars: Type.Optional(Type.Integer({ description: "最多返回字符数，默认 12000，最大 30000" })),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		const key = getApiKey();
		if (!key) {
			return {
				content: [{ type: "text" as const, text: "web_fetch 不可用：未配置 DEEPSEEK_API_KEY。" }],
				details: {},
			};
		}
		const p = params as Record<string, unknown>;
		const rawUrl = String(p.url || "").trim();
		let parsedUrl: URL;
		try {
			parsedUrl = new URL(rawUrl);
		} catch {
			return {
				content: [{ type: "text" as const, text: `无效 URL：${rawUrl}` }],
				details: {},
			};
		}
		if (parsedUrl.protocol !== "http:" && parsedUrl.protocol !== "https:") {
			return {
				content: [{ type: "text" as const, text: `仅支持 http/https 协议，已拒绝：${parsedUrl.protocol}` }],
				details: {},
			};
		}
		if (isPrivateOrLocalHost(parsedUrl.hostname)) {
			return {
				content: [{ type: "text" as const, text: `安全限制：禁止抓取本机或内网地址（${parsedUrl.hostname}）。` }],
				details: {},
			};
		}
		const rawMax = typeof p.max_chars === "number" && Number.isFinite(p.max_chars) ? Math.trunc(p.max_chars) : 12000;
		const maxChars = Math.min(30000, Math.max(500, rawMax));

		try {
			const res = await fetch(FETCH_URL, {
				method: "POST",
				headers: {
					Authorization: `Bearer ${key}`,
					"Content-Type": "application/json",
				},
				body: JSON.stringify({ url: parsedUrl.toString() }),
				signal: AbortSignal.timeout(25_000),
			});
			const text = await res.text();
			if (!res.ok) {
				return {
					content: [{ type: "text" as const, text: `网页抓取失败（HTTP ${res.status}）：${text.slice(0, 300)}` }],
					details: {},
				};
			}
			let content = text;
			try {
				const parsed = JSON.parse(text) as { content?: unknown };
				if (typeof parsed.content === "string") {
					content = parsed.content;
				}
			} catch {
				// fallback to raw text
			}
			content = content.trim();
			if (!content) {
				return {
					content: [{ type: "text" as const, text: "网页返回内容为空。" }],
					details: {},
				};
			}
			if (content.length > maxChars) {
				content = `${content.slice(0, maxChars)}\n\n[正文已截断，总长 ${content.length} 字符]`;
			}
			return {
				content: [{ type: "text" as const, text: content }],
				details: {},
			};
		} catch (err: unknown) {
			const msg = err instanceof Error ? err.message : String(err);
			return {
				content: [{ type: "text" as const, text: `网页抓取请求异常：${msg.slice(0, 300)}` }],
				details: {},
			};
		}
	},
});

export default (pi: ExtensionAPI) => {
	if (!getApiKey()) {
		process.stderr.write("[web_search_tool] not registered: DEEPSEEK_API_KEY unset\n");
		return;
	}
	pi.registerTool(webSearch);
	pi.registerTool(webFetch);
};
