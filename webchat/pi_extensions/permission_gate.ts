/**
 * Star Ring permission gate.
 *
 * Blocks dangerous bash commands and protected-path writes inside pi.
 * Disabled with XH_PI_PERMISSION_GATE=off.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import * as fs from "node:fs";
import * as path from "node:path";

const DANGEROUS_BASH: RegExp[] = [
	/\brm\s+(?:-[a-zA-Z]*[rf][a-zA-Z]*\s+)+(?:\/|~|\$HOME)(?:\s|\/|$)/,
	/\bsudo\b/,
	/\bmkfs(?:\.\w+)?\b/,
	/:\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:/,
	/\b(?:curl|wget)\b[^|\n]*\|\s*(?:ba|z)?sh\b/,
	/\bchmod\s+(?:-R\s+)?777\s+\/(?:\s|$)/,
	/\bchown\s+.*\s\/(?:\s|$)/,
	/(^|\s)>\s*\/(?:etc|bin|usr|boot)\//,
	/\bdd\s+if=.*\bof=\/dev\//,
];

const PROTECTED_PATH =
	/(^|\/)(\.env(\.[^/]+)?|[^/]*\.pem|id_rsa[^/]*|[^/]*\.key|credentials?(\.[^/]+)?)$/i;

function summarize(value: unknown, limit = 200): string {
	if (value === undefined || value === null) return "";
	let text: string;
	try {
		text = typeof value === "string" ? value : JSON.stringify(value);
	} catch {
		text = String(value);
	}
	return text.length > limit ? text.slice(0, limit) + "…" : text;
}

function appendEvent(event: Record<string, unknown>): void {
	const logPath = process.env.XH_PI_EVENT_LOG;
	if (!logPath) return;
	try {
		fs.appendFileSync(
			logPath,
			JSON.stringify({ ts: new Date().toISOString(), ...event }) + "\n",
			"utf8",
		);
	} catch {
		// never break a tool call because the audit log is unavailable
	}
}

export default function (pi: ExtensionAPI) {
	const mode = (process.env.XH_PI_PERMISSION_GATE || "on").trim().toLowerCase();
	if (mode === "off" || mode === "0" || mode === "false") return;

	pi.on("tool_call", async (event: any, ctx: any) => {
		const tool = String(event?.toolName || "");
		const input = (event?.input || {}) as Record<string, unknown>;
		let blockedReason = "";

		if (tool === "bash") {
			const command = String(input.command || "");
			if (DANGEROUS_BASH.some((pattern) => pattern.test(command))) {
				blockedReason = "星环权限门：危险 bash 命令被拦截";
			}
		} else if (tool === "write" || tool === "edit") {
			const rawPath = String(
				input.path || input.file_path || input.filePath || "",
			);
			if (rawPath) {
				const cwd = path.resolve(String(ctx?.cwd || process.cwd()));
				const resolved = path.resolve(cwd, rawPath);
				const inside =
					resolved === cwd || resolved.startsWith(cwd + path.sep);
				if (!inside) {
					blockedReason = "星环权限门：禁止写入工作区之外的路径";
				} else if (
					PROTECTED_PATH.test(resolved.replace(/\\/g, "/"))
				) {
					blockedReason = "星环权限门：禁止写入敏感文件（.env / 私钥）";
				}
			}
		}

		if (blockedReason) {
			appendEvent({
				type: "tool_blocked",
				tool,
				reason: blockedReason,
				input_summary: summarize(input.command || input.path || input),
			});
			return { block: true, reason: blockedReason };
		}
		return undefined;
	});
}
