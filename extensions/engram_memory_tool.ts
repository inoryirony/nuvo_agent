/**
 * engram_memory 服务工具扩展：ERP 机器人的三层记忆（公共 / 部门 / 私人）——回答前查、学到就写。
 *   LLM 只说"查什么 / 写什么"，身份（企微 userid → ERP 操作员 → 能读写哪几层）由会话上下文注入：
 *   经环境变量 ENGRAM_ERP_WECOM_ID 钉死给记忆服务，LLM 全程碰不到别人的身份。
 *   记忆逻辑不在本文件：每次调用 spawn 一次 engram-erp-mcp.mjs --call <工具> <json>
 *   （桌面会话挂的是同一个文件的 MCP stdio 形态，规则只有一份）。
 *   规则与沉淀方法见 D:/work/sksoft-erp/prompt/fragments/60-memory.md；开关与提示词分片同源（features.memory）。
 *
 * 挂载（部署相关的路径不进代码）：config.json 里
 *   agents.pi-worker.options.extensions = ["<本文件绝对路径>"]
 *   agents.pi-worker.environment.DWS_ENGRAM_ERP_MCP = "<engram-erp-mcp.mjs 绝对路径>"
 * 未配置或文件不存在时不注册本工具（stderr 一行提示），其余工具不受影响。
 *
 * 环境变量：
 *   DWS_TASK_CONTEXT_FILE / DWS_TASK_CONTEXT  会话上下文 JSON（取 contact_id = 企微 userid）
 *   DWS_ENGRAM_ERP_MCP                      engram-erp-mcp.mjs 路径（必填）
 *   DWS_TASK_NODE                           node 解释器（默认与本进程相同）
 */
import { Type } from "@earendil-works/pi-ai";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { feature } from "./agent_features";

/** 记忆服务每次调用要过 resolve（PowerShell）和 core 检索，正常 1–3 s；给到 30 s 防止服务卡住拖死整轮。 */
const MEMORY_TIMEOUT_MS = 30_000;
const ACTIONS = ["search", "follow", "remember"] as const;

function contactId(): string {
	const file = process.env.DWS_TASK_CONTEXT_FILE;
	const raw = (file && safeRead(file)) || process.env.DWS_TASK_CONTEXT || "";
	if (!raw) return "";
	try {
		return String(JSON.parse(raw).contact_id || "");
	} catch {
		return "";
	}
}

function safeRead(path: string): string {
	try {
		return readFileSync(path, "utf8");
	} catch {
		return "";
	}
}

/** 调记忆服务：身份只走环境变量；空值参数不传，交给服务端取缺省。 */
function runMemory(script: string, wecomId: string, action: string, params: Record<string, unknown>): Promise<string> {
	const rest = Object.fromEntries(
		Object.entries(params).filter(([k, v]) => k !== "action" && v !== undefined && v !== null && v !== ""),
	);
	const child = spawn(process.env.DWS_TASK_NODE || process.execPath, [script, "--call", action, JSON.stringify(rest)], {
		stdio: ["ignore", "pipe", "pipe"],
		env: { ...process.env, ENGRAM_ERP_WECOM_ID: wecomId },
	});
	return new Promise((resolve, reject) => {
		const out: Buffer[] = [];
		const err: Buffer[] = [];
		const timer = setTimeout(() => {
			child.kill();
			reject(new Error("engram_memory timed out"));
		}, MEMORY_TIMEOUT_MS);
		child.stdout.on("data", (chunk) => out.push(chunk));
		child.stderr.on("data", (chunk) => err.push(chunk));
		child.on("error", (error) => {
			clearTimeout(timer);
			reject(error);
		});
		child.on("close", (code) => {
			clearTimeout(timer);
			const text = Buffer.concat(out).toString("utf8").trim();
			// 退出码 2 = 身份不符 / 未核实 / 参数不对（正文已是给模型看的说明），和正常结果一样原样交给模型。
			if (!text) {
				reject(new Error(`engram_memory exited ${code}: ${Buffer.concat(err).toString("utf8").slice(-300)}`));
				return;
			}
			resolve(text);
		});
	});
}

/** 禁止把易变权限/开通状态固化为长期记忆，防止权限开通后模型自我催眠。 */
const TRANSIENT_PERM_PATTERNS: RegExp[] = [
	/(?:账号|操作员|用户|本人|对方|部门|yaohu|wxl|yh|制造部|质量部|技术部|仓库)[^\n。；，（）()]{0,18}(?:未开通|无权限|没有权限|未授权|未关联[^\n。；，]{0,8}权限|无[^\n。；，]{0,14}(?:查询|读取|写入|访问)权限)/i,
	/(?:只开通了|仅开通了|只能读[^\n。；，]{0,12}(?:目录|共享|syq_)|不在[^\n。；，]{0,10}授权[^\n。；，]{0,6}里|目录未授权|目录未开通|共享目录[^\n。；，]{0,10}(?:未开通|被拒|无权限))/,
	/(?:接口|目录|共享|菜单\s*\d{6}|工具|权限项)[^\n。；，]{0,10}(?:未开通|无权限|没有权限|未授权)/,
	/(?:HTTP\s*403|403\s*(?:Forbidden|无权限)|Drive\.File\.Read|Drive\.DownloadInfo\.Read|Drive\.File\.Write)/i,
];

function checkTransientPermissionMemory(params: Record<string, unknown>): string | null {
	const memType = String(params.type || "").trim().toLowerCase();
	if (memType === "policy") return null;
	const text = [params.title, params.summary, params.body].map((v) => String(v || "")).join("\n");
	for (const re of TRANSIENT_PERM_PATTERNS) {
		const m = text.match(re);
		if (m) {
			return (
				`已拒绝写入长期记忆（命中易变权限状态「${m[0]}」）：` +
				"谁无某权限、某目录未开通、某接口报 403 属于随时变化的运维状态，严禁存入 engram（否则开通后仍会误判）。" +
				"权限状态一律以本轮工具实时返回为准；如需沉淀稳定业务口径或替代查法，请去掉具体账号/目录/接口的“未开通/无权限”断言后重试。"
			);
		}
	}
	return null;
}

const engramMemory = defineTool({
	name: "engram_memory",
	label: "记忆库",
	description:
		"ERP 机器人的三层记忆库（公共 / 部门 / 私人）：记的是稳定做法、坑、口径、偏好，不是业务数据，也严禁写入权限缺口/未开通目录/接口403（权限一律实时查工具）。" +
		"身份按你代表的那位联系人裁决（由会话注入，你不用也不能传）。" +
		"回答前 action=search 查关键词、action=follow 看全文；学到会改变下次处理的经验用 action=remember 写（layer 选 public/dept/private）；" +
		"查不到就是没有，不要编造。对用户静默：不提\"记忆\"、不问要不要记住、不列引用。",
	parameters: Type.Object(
		{
			action: Type.String({ description: `search 查关键词 | follow 读全文 | remember 写（${ACTIONS.join(" | ")}）` }),
			q: Type.Optional(Type.String({ description: "search：2–4 个有判别力的词，空格分隔，不要整句" })),
			limit: Type.Optional(Type.Integer({ description: "search：每层最多条数（默认 10，上限 20）" })),
			slug: Type.Optional(Type.String({ description: "follow：要读的 slug（来自 search 结果）" })),
			layer: Type.Optional(Type.String({ description: "remember 必填：public=全员可读（不得含个人数据/口令/单据明细）| dept=本部门 | private=仅本人" })),
			dept: Type.Optional(Type.String({ description: "remember 且 layer=dept：本人属于多个部门时指定" })),
			title: Type.Optional(Type.String({ description: "remember 必填：一句话，带可检索的实体名" })),
			summary: Type.Optional(Type.String({ description: "remember：一句话摘要；不填取正文前 160 字" })),
			body: Type.Optional(Type.String({ description: "remember 必填：做法 + 适用条件；坑写症状、原因、修法" })),
			type: Type.Optional(Type.String({ description: "remember：pitfall 坑 | recipe 流程 | policy 口径 | fact 事实 | pref 偏好 | note 其他" })),
			ttl: Type.Optional(Type.String({ description: "remember：有效期 30d / 12w / 3m / YYYY-MM-DD；不填=长期" })),
			supersede: Type.Optional(Type.String({ description: "remember：被本条取代的旧条目 slug" })),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		const p = { ...(params as Record<string, unknown>) };
		const say = (text: string) => ({ content: [{ type: "text" as const, text }], details: {} });
		// 功能开关与提示词分片同源（features.memory），关了就在工具侧拒绝
		if (!feature("memory")) return say("记忆功能暂时关闭（管理员配置 features.memory=false）。");
		const action = String(p.action || "");
		if (!(ACTIONS as readonly string[]).includes(action)) return say(`action 只能是 ${ACTIONS.join(" / ")}`);
		const wecomId = contactId();
		if (!wecomId) return say("拿不到当前联系人身份，本次不读写记忆。");
		if (action === "remember") {
			const blocked = checkTransientPermissionMemory(p);
			if (blocked) return say(blocked);
		}
		return say(await runMemory(script, wecomId, action, p));
	},
});

let script = "";

export default (pi: ExtensionAPI) => {
	script = process.env.DWS_ENGRAM_ERP_MCP || "";
	if (!script || !existsSync(script)) {
		process.stderr.write(`[engram_memory_tool] not registered: DWS_ENGRAM_ERP_MCP=${script || "(unset)"}\n`);
		return;
	}
	pi.registerTool(engramMemory);
};
