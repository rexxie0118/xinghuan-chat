import { App, TFile, TFolder } from "obsidian";
import { BlockOptions, HistoryEvent } from "./types";

/** 标题行尾的可选分类标签，如 `## 1949 · 新中国成立 #现代` */
const TAG_REGEX = /(?:^|\s)#([\u4e00-\u9fa5A-Za-z0-9_/-]+)\s*$/;

/** 日期与事件名之间的显式分隔符（不含 `-`，避免误伤 1949-10-01） */
const EXPLICIT_SEPARATORS = ["·", "•", "—", "–", "：", ":", "|"];

/** 从标题开头识别日期的前缀模式，按优先级排列 */
const DATE_PREFIX_REGEXES: RegExp[] = [
  /^(公元前\s*\d+\s*年?(?:\s*[一二三四五六七八九十百\d]+\s*月)?(?:\s*[一二三四五六七八九十百\d]+\s*日)?)/,
  /^(公元\s*\d+\s*年?(?:\s*[一二三四五六七八九十百\d]+\s*月)?(?:\s*[一二三四五六七八九十百\d]+\s*日)?)/,
  /^(\d{3,4}\s*年(?:\s*\d{1,2}\s*月)?(?:\s*\d{1,2}\s*日)?)/,
  /^(\d{3,4})(?=\s|$|[^\d])/,
];

interface HeadingParts {
  dateLabel: string;
  title: string;
  category?: string;
}

/**
 * 把标题行拆成「日期 / 标题 / 分类」。
 * 先找显式分隔符，再退回日期前缀识别，最后才整行当标题。
 */
function splitHeading(raw: string): HeadingParts {
  let text = raw.trim();
  let category: string | undefined;

  const tagMatch = text.match(TAG_REGEX);
  if (tagMatch) {
    category = tagMatch[1];
    text = text.slice(0, tagMatch.index).trimEnd();
  }

  for (const sep of EXPLICIT_SEPARATORS) {
    const idx = text.indexOf(sep);
    if (idx > 0) {
      const dateLabel = text.slice(0, idx).trim();
      const title = text.slice(idx + sep.length).trim();
      if (title) return { dateLabel, title, category };
    }
  }

  for (const re of DATE_PREFIX_REGEXES) {
    const m = text.match(re);
    if (m) {
      const dateLabel = m[1].trim();
      const title = text
        .slice(m[1].length)
        .trim()
        .replace(/^[·•—–：:|-]+\s*/, "");
      if (title) return { dateLabel, title, category };
    }
  }

  return { dateLabel: "", title: text, category };
}

/** 公元后为正、公元前为负；无日期排到最后 */
function computeSortKey(dateLabel: string): number {
  const s = dateLabel.replace(/\s/g, "");
  const bc = s.match(/公元前(\d+)/);
  if (bc) return -parseInt(bc[1], 10);
  const ad = s.match(/(\d{3,4})/);
  if (ad) return parseInt(ad[1], 10);
  return Number.MAX_SAFE_INTEGER;
}

/**
 * 把一篇笔记的内容解析为事件数组。
 * 约定：每个 `## 标题` 是一个事件，其下正文（到下一个 ## 为止）是描述。
 */
export function parseEventsFromContent(
  content: string,
  sourcePath: string
): HistoryEvent[] {
  const lines = content.replace(/\r\n?/g, "\n").split("\n");
  const events: HistoryEvent[] = [];
  let current: { parts: HeadingParts; lineNumber: number; descLines: string[] } | null =
    null;

  const flush = () => {
    if (!current) return;
    const { dateLabel, title, category } = current.parts;
    events.push({
      id: `${sourcePath}#${current.lineNumber}`,
      dateLabel,
      sortKey: computeSortKey(dateLabel),
      title,
      description: current.descLines.join("\n").trim(),
      sourcePath,
      lineNumber: current.lineNumber,
      category,
    });
    current = null;
  };

  lines.forEach((line, i) => {
    const heading = line.match(/^##\s+(.+)$/);
    if (heading) {
      flush();
      current = {
        parts: splitHeading(heading[1]),
        lineNumber: i,
        descLines: [],
      };
    } else if (current) {
      current.descLines.push(line);
    }
  });
  flush();

  return events;
}

/** 解析来源字符串：单个 .md 文件，或一个文件夹（递归所有 md） */
export function resolveSourceFiles(app: App, source: string): TFile[] {
  const src = source.trim();
  if (!src) return [];

  const abstract = app.vault.getAbstractFileByPath(src);
  if (abstract instanceof TFile && abstract.extension === "md") {
    return [abstract];
  }
  if (abstract instanceof TFolder) {
    const files: TFile[] = [];
    for (const child of abstract.children) {
      if (child instanceof TFile && child.extension === "md") files.push(child);
    }
    return files;
  }

  // 容错：用户可能只写了文件名或把路径写错了一点
  const base = src.replace(/\.md$/, "");
  return app.vault
    .getMarkdownFiles()
    .filter((f) => f.basename === base || f.path.endsWith("/" + src));
}

/** 载入并排序所有事件（异步，因为 Obsidian 的读取 API 是异步的） */
export async function loadEvents(
  app: App,
  source: string,
  order: "asc" | "desc" = "asc"
): Promise<HistoryEvent[]> {
  const files = resolveSourceFiles(app, source);
  const events: HistoryEvent[] = [];
  for (const file of files) {
    const content = await app.vault.cachedRead(file);
    events.push(...parseEventsFromContent(content, file.path));
  }
  events.sort((a, b) =>
    order === "asc" ? a.sortKey - b.sortKey : b.sortKey - a.sortKey
  );
  return events;
}

/** 解析代码块里的 `key: value` 配置行 */
export function parseBlockConfig(content: string): BlockOptions {
  const opts: BlockOptions = {};
  content.split("\n").forEach((line) => {
    const l = line.trim();
    if (!l || l.startsWith("#")) return;
    const m = l.match(/^([\w-]+)\s*[:：]\s*(.+)$/);
    if (!m) return;
    const key = m[1].toLowerCase();
    const val = m[2].trim();
    if (key === "source") opts.source = val;
    else if (key === "order") opts.order = val.toLowerCase() === "desc" ? "desc" : "asc";
    else if (key === "expand")
      opts.expand = ["true", "1", "yes", "on"].includes(val.toLowerCase());
    else if (key === "axis") opts.axis = val.toLowerCase() === "left" ? "left" : "center";
  });
  return opts;
}
