import { Type } from "@earendil-works/pi-ai";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { readFileSync } from "node:fs";

const DEFAULT_ASR_URL = "http://127.0.0.1:8826/api/local/transcribe";
const TIMEOUT_MS = 125_000;

interface TaskCtx {
	contactId: string;
	channel: string;
	laneDir: string;
	localAsrToken: string;
	localAsrKey: string;
	isOwner: boolean;
}

function readTaskContext(): TaskCtx {
	let raw = "";
	const ctxFile = (process.env.DWS_TASK_CONTEXT_FILE || "").trim();
	if (ctxFile) {
		try {
			raw = readFileSync(ctxFile, "utf-8");
		} catch {
			raw = "";
		}
	}
	if (!raw) raw = (process.env.DWS_TASK_CONTEXT || "").trim();
	if (!raw) {
		return { contactId: "", channel: "", laneDir: "", localAsrToken: "", localAsrKey: "", isOwner: false };
	}
	try {
		const obj = JSON.parse(raw) as Record<string, unknown>;
		const contactId = String(obj.conversation_id || obj.contact_id || obj.speaker_id || "").trim();
		const channel = String(obj.channel || "").trim();
		const laneDir = String(obj.lane_dir || "").trim();
		const localAsrToken = String(obj.local_asr_token || "").trim();
		const localAsrKey = String(obj.local_asr_key || "").trim();
		const role = String(obj.speaker_role || "").trim().toLowerCase();
		const isOwner = role === "owner" || obj.is_owner === true;
		return { contactId, channel, laneDir, localAsrToken, localAsrKey, isOwner };
	} catch {
		return { contactId: "", channel: "", laneDir: "", localAsrToken: "", localAsrKey: "", isOwner: false };
	}
}

const audioTranscribe = defineTool({
	name: "audio_transcribe",
	label: "语音转文本",
	description:
		"把钉钉语音原音频（ogg/opus/amr/wav/mp3/m4a）交给本机 Qwen3-ASR 0.6B（含厂内热词）重新转写成准确文字。" +
		"当钉钉自带语音识别结果有错词、为空、或包含英文/泰语等非普通话时调用。",
	parameters: Type.Object(
		{
			path: Type.String({
				description: "消息附件里 [audio] 后面的原音频本地绝对路径",
			}),
			language: Type.Optional(
				Type.String({
					description:
						"可选语言提示：留空默认中文（带厂内热词）；非普通话传 'auto' 或具体语言如 'en'、'th'、'ja'、'ko'（不加中文热词）。",
				}),
			),
			hotwords: Type.Optional(
				Type.Union([Type.String(), Type.Boolean()], {
					description: "可选额外热词（逗号或换行分隔）；传 false 可关闭厂内热词表。",
				}),
			),
		},
		{ additionalProperties: false },
	),
	async execute(_id, params) {
		const p = params as Record<string, unknown>;
		const audioPath = String(p.path || "").trim();
		if (!audioPath) {
			const err = { ok: false, error: "missing_path" };
			return { content: [{ type: "text" as const, text: JSON.stringify(err) }], details: err };
		}
		const url = (process.env.PULSAR_LOCAL_ASR_URL || DEFAULT_ASR_URL).trim();
		const ctx = readTaskContext();
		const body: Record<string, unknown> = { path: audioPath };
		if (typeof p.language === "string" && p.language.trim()) {
			body.language = p.language.trim();
		}
		if (p.hotwords === false) {
			body.hotwords = false;
		} else if (typeof p.hotwords === "string") {
			body.hotwords = p.hotwords;
		}
		// Fail-closed: non-owner callers must present a verified identity/scope token.
		const headers: Record<string, string> = { "Content-Type": "application/json" };
		if (ctx.isOwner) {
			if (ctx.localAsrKey) {
				headers["X-Local-Transcribe-Key"] = ctx.localAsrKey;
			}
		} else {
			if (!ctx.contactId && !ctx.localAsrToken) {
				const err = { ok: false, error: "missing_caller_context" };
				return { content: [{ type: "text" as const, text: JSON.stringify(err) }], details: err };
			}
			if (ctx.contactId) {
				const prefixed =
					ctx.channel && !ctx.contactId.includes(":")
						? `${ctx.channel}:${ctx.contactId}`
						: ctx.contactId;
				body.caller_id = prefixed;
			}
			if (ctx.localAsrToken) {
				headers["X-Local-Transcribe-Scope"] = ctx.localAsrToken;
			}
			const ownWorkspace = (process.env.PULSAR_AIDE_OWN_WORKSPACE || ctx.laneDir || "").trim();
			if (ownWorkspace) {
				body.lane_dir = ownWorkspace;
			}
		}
		const ac = new AbortController();
		const timer = setTimeout(() => ac.abort(), TIMEOUT_MS);
		try {
			const resp = await fetch(url, {
				method: "POST",
				headers,
				body: JSON.stringify(body),
				signal: ac.signal,
			});
			const text = await resp.text();
			let parsed: Record<string, unknown>;
			try {
				parsed = JSON.parse(text) as Record<string, unknown>;
			} catch {
				parsed = { ok: false, status: resp.status, error: text.slice(0, 300) };
			}
			if (resp.status === 413 || parsed.error === "file_too_large") {
				parsed.hint =
					"该音频超过单聊快速转写上限（25MB），请引导同事打开会议助手网页端上传（支持最大 500MB 长录音并自动生成会议纪要），不要反复重试 audio_transcribe。";
			}
			return {
				content: [{ type: "text" as const, text: JSON.stringify(parsed, null, 2) }],
				details: parsed,
			};
		} catch (e: unknown) {
			const msg = e instanceof Error ? e.message : String(e);
			const err = {
				ok: false,
				error: `local_asr_unreachable: ${msg}`,
				hint: "本机 8826 语音服务可能正在重启，请稍后重试或暂以钉钉识别文字为准。",
			};
			return { content: [{ type: "text" as const, text: JSON.stringify(err) }], details: err };
		} finally {
			clearTimeout(timer);
		}
	},
});

export default (pi: ExtensionAPI) => {
	pi.registerTool(audioTranscribe);
};
