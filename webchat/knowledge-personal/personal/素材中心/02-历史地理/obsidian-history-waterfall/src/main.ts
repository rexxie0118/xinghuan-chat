import { MarkdownRenderChild, Plugin, WorkspaceLeaf } from "obsidian";
import { loadEvents, parseBlockConfig } from "./parser";
import { renderTimeline, settingsToRenderOptions } from "./renderer";
import { HistoryWaterfallSettingTab } from "./settings";
import { DEFAULT_SETTINGS, HistoryWaterfallSettings } from "./types";
import { HistoryWaterfallView, VIEW_TYPE } from "./view";

export default class HistoryWaterfallPlugin extends Plugin {
  settings!: HistoryWaterfallSettings;

  async onload(): Promise<void> {
    await this.loadSettings();

    // 入口一：独立视图
    this.registerView(
      VIEW_TYPE,
      (leaf: WorkspaceLeaf) => new HistoryWaterfallView(leaf, this)
    );
    this.addRibbonIcon("history", "打开历史瀑布流", () => {
      void this.activateView();
    });

    this.addCommand({
      id: "open-history-waterfall",
      name: "打开历史瀑布流",
      callback: () => void this.activateView(),
    });
    this.addCommand({
      id: "refresh-history-waterfall",
      name: "刷新历史瀑布流",
      callback: () => void this.refreshViews(),
    });

    // 入口二：代码块
    this.registerMarkdownCodeBlockProcessor(
      "history-waterfall",
      async (source, el, ctx) => {
        const opts = parseBlockConfig(source);
        const src = opts.source ?? this.settings.source;
        const order = opts.order ?? this.settings.order;
        const events = await loadEvents(this.app, src, order);

        const renderOpts = settingsToRenderOptions(this.settings);
        if (opts.expand !== undefined) renderOpts.expandByDefault = opts.expand;
        if (opts.axis) renderOpts.axisPosition = opts.axis;

        const child = new MarkdownRenderChild(el);
        ctx.addChild(child);
        await renderTimeline(this.app, el, events, child, renderOpts);
      }
    );

    this.addSettingTab(new HistoryWaterfallSettingTab(this.app, this));
  }

  async activateView(): Promise<void> {
    const { workspace } = this.app;
    let leaf: WorkspaceLeaf | null =
      workspace.getLeavesOfType(VIEW_TYPE)[0] ?? null;
    if (!leaf) {
      leaf = workspace.getRightLeaf(false) ?? workspace.getLeaf(true);
      await leaf.setViewState({ type: VIEW_TYPE, active: true });
    }
    workspace.revealLeaf(leaf);
    await (leaf.view as HistoryWaterfallView).refresh();
  }

  async refreshViews(): Promise<void> {
    for (const leaf of this.app.workspace.getLeavesOfType(VIEW_TYPE)) {
      await (leaf.view as HistoryWaterfallView).refresh();
    }
  }

  async loadSettings(): Promise<void> {
    this.settings = Object.assign({}, DEFAULT_SETTINGS, await this.loadData());
  }

  async saveSettings(): Promise<void> {
    await this.saveData(this.settings);
  }
}
