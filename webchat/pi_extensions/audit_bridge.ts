/**
 * Star Ring audit bridge.
 *
 * Appends tool_call / tool_result / agent_end events as JSONL to
 * process.env.XH_PI_EVENT_LOG. Never throws.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import * as fs from "node:fs";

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
		// audit is best-effort
	}
}

export default function (pi: ExtensionAPI) {
	pi.on("tool_call", async (event: any) => {
		const tool = String(event?.toolName || "");
		const input = (event?.input || {}) as Record<string, unknown>;
		const summary =
			tool === "bash"
				? summarize(input.command)
				: summarize(input.path || input.file_path || input);
		appendEvent({ type: "tool_call", tool, input_summary: summary });
	});

	pi.on("tool_result", async (event: any) => {
		const tool = String(event?.toolName || "");
		const isError = Boolean(event?.isError);
		appendEvent({
			type: "tool_result",
			tool,
			is_error: isError,
			output_summary: summarize(
				event?.content ?? event?.details ?? "",
			),
		});
	});

	pi.on("agent_end", async (event: any) => {
		const messages = Array.isArray(event?.messages)
			? event.messages.length
			: 0;
		appendEvent({ type: "agent_end", messages });
	});
}
