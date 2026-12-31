/**
 * Shared DWS_TASK_CONTEXT_FILE / DWS_TASK_CONTEXT reader & parser for Pi extensions.
 *
 * Centralizes UTF-8 BOM stripping and safe JSON parsing while exposing both
 * raw and normalized fields so each extension can preserve its own channel/prefix
 * semantics (raw vs bare contact ID, channel mismatch checks, priority fallbacks).
 */
import { readFileSync } from "node:fs";

export interface ParsedTaskContext {
	raw: Record<string, unknown> | null;
	rawContactId: string;
	bareContactId: string;
	channel: string;
	conversationId: string;
	chatType: string;
}

export interface TaskContextResult extends ParsedTaskContext {
	ctxFile: string;
}

export function readUtf8NoBom(filePath: string): string {
	try {
		return readFileSync(filePath, "utf8").replace(/^\uFEFF/, "");
	} catch {
		return "";
	}
}

export function parseTaskContext(rawText: string): ParsedTaskContext {
	const empty: ParsedTaskContext = {
		raw: null,
		rawContactId: "",
		bareContactId: "",
		channel: "",
		conversationId: "",
		chatType: "",
	};
	const cleaned = String(rawText || "").replace(/^\uFEFF/, "").trim();
	if (!cleaned) return empty;
	try {
		const parsed = JSON.parse(cleaned) as unknown;
		if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return empty;
		const raw = parsed as Record<string, unknown>;
		const rawContactId = String(raw.contact_id || "").trim();
		const explicitChannel = String(raw.channel || "").trim().toLowerCase();
		const idx = rawContactId.indexOf(":");
		let bareContactId = rawContactId;
		let prefixChannel = "";
		if (idx > 0) {
			prefixChannel = rawContactId.slice(0, idx).trim().toLowerCase();
			bareContactId = rawContactId.slice(idx + 1).trim();
		}
		return {
			raw,
			rawContactId,
			bareContactId,
			channel: explicitChannel || prefixChannel,
			conversationId: String(raw.conversation_id || "").trim(),
			chatType: String(raw.chat_type || "").trim().toLowerCase(),
		};
	} catch {
		return empty;
	}
}

export function readTaskContext(): TaskContextResult {
	const ctxFile = (process.env.DWS_TASK_CONTEXT_FILE || "").trim();
	let rawText = ctxFile ? readUtf8NoBom(ctxFile) : "";
	if (!rawText.trim()) {
		rawText = (process.env.DWS_TASK_CONTEXT || "").replace(/^\uFEFF/, "");
	}
	return { ...parseTaskContext(rawText), ctxFile };
}
