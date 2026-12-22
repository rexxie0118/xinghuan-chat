import { App, Component, MarkdownRenderer } from "obsidian";
import { HistoryEvent, HistoryWaterfallSettings } from "./types";

/** 用户手动折叠过的节点，切换视图时保持状态 */
const collapsedState = new Set<string>();

async function renderDescription(
  app: App,
  markdown: string,
  el: HTMLElement,
  sourcePath: string,
  component: Component
): Promise<void> {
  // 新签名带 app；旧签名不带。两者都兼容，避免版本差异导致空白。
  try {
    await (MarkdownRenderer as any).render(
      app,
      markdown,
      el,
      sourcePath,
      component
    );
  } catch {
    await (MarkdownRenderer as any).renderMarkdown(
      markdown,
      el,
      sourcePath,
      component
    );
  }
}

export interface RenderOptions {
  expandByDefault: boolean;
  showSourceLink: boolean;
  axisPosition: "center" | "left";
}

/** 把事件渲染成一条垂直时间轴瀑布。所有元素用 DOM API 创建，避免注入风险。 */
export async function renderTimeline(
  app: App,
  container: HTMLElement,
  events: HistoryEvent[],
  component: Component,
  options: RenderOptions,
  heading?: string
): Promise<void> {
  container.empty();
  container.addClass("hw-root");
  container.addClass(`hw-axis-${options.axisPosition}`);

  const head = container.createDiv("hw-head");
  head.createDiv({ cls: "hw-title", text: heading ?? "历史长河" });
  head.createDiv({
    cls: "hw-meta",
    text: `共 ${events.length} 个事件 · ${events.length ? (events[0].sortKey <= events[events.length - 1].sortKey ? "从古至今" : "从今到古") : ""}`,
  });

  const timeline = container.createDiv("hw-timeline");

  if (events.length === 0) {
    timeline.createDiv({
      cls: "hw-empty",
      text: "没有找到事件。请在插件设置里指定事件源（某个笔记或文件夹），并确认笔记中使用了「## 年份 · 事件名」这样的二级标题。",
    });
    return;
  }

  for (const event of events) {
    const wrapper = timeline.createDiv("hw-event");
    wrapper.setAttribute("data-event-id", event.id);
    wrapper.createDiv("hw-node");

    const card = wrapper.createDiv("hw-card");
    const cardHead = card.createDiv("hw-card-head");
    cardHead.createEl("span", {
      cls: "hw-date",
      text: event.dateLabel || "年代不详",
    });
    cardHead.createEl("span", { cls: "hw-card-title", text: event.title });
    if (event.category) {
      cardHead.createEl("span", { cls: "hw-category", text: "#" + event.category });
    }

    const body = card.createDiv("hw-card-body");
    if (event.description) {
      await renderDescription(
        app,
        event.description,
        body,
        event.sourcePath,
        component
      );
    } else {
      body.createEl("p", { cls: "hw-empty-desc", text: "（暂无描述）" });
    }

    const footer = card.createDiv("hw-card-footer");
    if (options.showSourceLink) {
      const link = footer.createEl("button", {
        cls: "hw-source-link",
        text: "↗ 打开原文",
      });
      link.addEventListener("click", () => {
        app.workspace.openLinkText(event.sourcePath, event.sourcePath, false);
      });
    }

    let collapsed = collapsedState.has(event.id);
    if (!collapsedState.has(event.id) && !options.expandByDefault) {
      collapsed = true;
    }
    if (collapsed) card.addClass("hw-collapsed");

    const toggle = footer.createEl("button", {
      cls: "hw-toggle",
      text: collapsed ? "展开" : "收起",
    });
    toggle.addEventListener("click", () => {
      collapsed = !collapsed;
      card.toggleClass("hw-collapsed", collapsed);
      toggle.textContent = collapsed ? "展开" : "收起";
      if (collapsed) collapsedState.add(event.id);
      else collapsedState.delete(event.id);
    });
  }
}

export function settingsToRenderOptions(
  settings: HistoryWaterfallSettings
): RenderOptions {
  return {
    expandByDefault: settings.expandByDefault,
    showSourceLink: settings.showSourceLink,
    axisPosition: settings.axisPosition,
  };
}
