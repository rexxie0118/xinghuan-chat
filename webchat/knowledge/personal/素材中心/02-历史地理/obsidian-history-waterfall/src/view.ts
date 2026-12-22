import { ItemView, WorkspaceLeaf } from "obsidian";
import type HistoryWaterfallPlugin from "./main";
import { loadEvents } from "./parser";
import { renderTimeline, settingsToRenderOptions } from "./renderer";

export const VIEW_TYPE = "history-waterfall-view";

export class HistoryWaterfallView extends ItemView {
  plugin: HistoryWaterfallPlugin;

  constructor(leaf: WorkspaceLeaf, plugin: HistoryWaterfallPlugin) {
    super(leaf);
    this.plugin = plugin;
  }

  getViewType(): string {
    return VIEW_TYPE;
  }

  getDisplayText(): string {
    return "历史瀑布流";
  }

  getIcon(): string {
    return "history";
  }

  async onOpen(): Promise<void> {
    await this.refresh();
  }

  async refresh(): Promise<void> {
    const { settings, app } = this.plugin;
    const events = await loadEvents(app, settings.source, settings.order);
    await renderTimeline(
      app,
      this.contentEl,
      events,
      this,
      settingsToRenderOptions(settings)
    );
  }
}
