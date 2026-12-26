/**
 * Star Ring domain tools for pi (local runtime only).
 *
 * Bridges the xh-* CLIs (vault / kb / time) into typed pi custom tools.
 * Requires the Star Ring repo on disk (XH_REPO_ROOT); not synced into the
 * container runtime because the repo is not mounted there.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { StringEnum } from "@earendil-works/pi-ai";
import { Type } from "typebox";
import { execFile } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

const MAX_OUTPUT = 8000;

function repoRoot(): string {
	const fromEnv = (process.env.XH_REPO_ROOT || "").trim();
	if (fromEnv) return fromEnv;
	try {
		return path.resolve(
			path.dirname(fileURLToPath(import.meta.url)),
			"..",
			"..",
		);
	} catch {
		return process.cwd();
	}
}

function runScript(script: string, args: string[]): Promise<string> {
	const root = repoRoot();
	const scriptPath = path.join(root, "scripts", script);
	return new Promise((resolve) => {
		if (!fs.existsSync(scriptPath)) {
			resolve(`星环工具不可用：找不到 ${scriptPath}`);
			return;
		}
		execFile(
			scriptPath,
			args,
			{
				cwd: root,
				timeout: 20000,
				maxBuffer: 1024 * 1024,
				env: process.env,
			},
			(error, stdout, stderr) => {
				let text = String(stdout || "").trim();
				if (error) {
					const detail = String(stderr || error.message || "").trim();
					text = `${text}${text ? "\n" : ""}[错误] ${detail || "执行失败"}`.trim();
				}
				resolve((text || "(无输出)").slice(0, MAX_OUTPUT));
			},
		);
	});
}

export default function (pi: ExtensionAPI) {
	pi.registerTool({
		name: "xh_vault_search",
		label: "xh_vault_search",
		description:
			"搜索星环个人 Obsidian 笔记（vault）的关键词命中。返回 相对路径:行号: 内容。",
		promptSnippet: "xh_vault_search — 搜索个人 Obsidian 笔记关键词",
		parameters: Type.Object({
			query: Type.String({ description: "搜索关键词" }),
			limit: Type.Optional(
				Type.Number({ description: "返回条数（默认 5）" }),
			),
		}),
		async execute(_toolCallId: string, params: any) {
			const text = await runScript("xh-vault", [
				"search",
				String(params?.query || ""),
				"--limit",
				String(params?.limit ?? 5),
			]);
			return { content: [{ type: "text", text }], details: {} };
		},
	});

	pi.registerTool({
		name: "xh_vault_read",
		label: "xh_vault_read",
		description: "读取个人 vault 中的一篇 markdown 笔记（可按标题截取）。",
		promptSnippet: "xh_vault_read — 读取一篇个人 Obsidian 笔记原文",
		parameters: Type.Object({
			path: Type.String({ description: "vault 相对路径（如 笔记.md）" }),
			heading: Type.Optional(
				Type.String({ description: "只输出该标题开始的段落" }),
			),
		}),
		async execute(_toolCallId: string, params: any) {
			const args = ["read", String(params?.path || "")];
			if (params?.heading) args.push("--heading", String(params.heading));
			const text = await runScript("xh-vault", args);
			return { content: [{ type: "text", text }], details: {} };
		},
	});

	pi.registerTool({
		name: "xh_kb_search",
		label: "xh_kb_search",
		description:
			"检索星环企业知识库（PostgreSQL + RLS）。返回 kb 标签、标题与片段。",
		promptSnippet: "xh_kb_search — 检索企业知识库（可指定 kb 或全部）",
		parameters: Type.Object({
			query: Type.String({ description: "检索词" }),
			kb: Type.Optional(
				Type.String({ description: "知识库 ID（如 hr / engineering / common）" }),
			),
			k: Type.Optional(Type.Number({ description: "返回条数（默认 6）" })),
		}),
		async execute(_toolCallId: string, params: any) {
			const args = ["search", String(params?.query || "")];
			if (params?.kb) args.push("--kb", String(params.kb));
			else args.push("--all");
			args.push("--k", String(params?.k ?? 6));
			const text = await runScript("xh-kb", args);
			return { content: [{ type: "text", text }], details: {} };
		},
	});

	pi.registerTool({
		name: "xh_kb_doc",
		label: "xh_kb_doc",
		description: "按文档标题读取企业知识库中的整篇正文。",
		promptSnippet: "xh_kb_doc — 按标题读取企业知识库整篇文档",
		parameters: Type.Object({
			title: Type.String({ description: "文档标题" }),
		}),
		async execute(_toolCallId: string, params: any) {
			const text = await runScript("xh-kb", [
				"doc",
				String(params?.title || ""),
			]);
			return { content: [{ type: "text", text }], details: {} };
		},
	});

	pi.registerTool({
		name: "xh_time",
		label: "xh_time",
		description:
			"日期时间工具（Asia/Shanghai）：now / plus <Nd|Nw|Nm> / weekday <YYYY-MM-DD> / diff <YYYY-MM-DD>。",
		promptSnippet: "xh_time — 计算日期/星期（避免日期幻觉）",
		parameters: Type.Object({
			op: StringEnum(["now", "plus", "weekday", "diff"] as const),
			arg: Type.Optional(
				Type.String({ description: "plus/weekday/diff 的参数" }),
			),
		}),
		async execute(_toolCallId: string, params: any) {
			const args = [String(params?.op || "now")];
			if (params?.arg) args.push(String(params.arg));
			const text = await runScript("xh-time", args);
			return { content: [{ type: "text", text }], details: {} };
		},
	});
}
