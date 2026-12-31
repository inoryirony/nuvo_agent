/**
 * Lightweight Pi hook that registers `agent-home/skills/` with Pi's resource discovery.
 * Extracted from `extensions/browser_tool.ts` so skills stay available after browser migrates to ToolGateway.
 */
import { existsSync } from "node:fs";
import { join } from "node:path";

interface MinimalExtensionAPI {
	on(event: string, handler: (...args: any[]) => unknown): unknown;
}

const BROWSER_DIR = process.env.NUVO_BROWSER_DIR || "D:\\work\\erp-pilot\\browser";

export default function nuvoSkillsDiscoverExtension(pi: MinimalExtensionAPI): void {
	try {
		const dir = join(BROWSER_DIR, "..", "agent-home", "skills");
		if (existsSync(dir)) {
			pi.on("resources_discover", async () => ({ skillPaths: [dir] }));
		}
	} catch (err) {
		process.stderr.write(
			"[skills_discover] skill registration failed: " + (err instanceof Error ? err.message : String(err)) + "\n",
		);
	}
}
