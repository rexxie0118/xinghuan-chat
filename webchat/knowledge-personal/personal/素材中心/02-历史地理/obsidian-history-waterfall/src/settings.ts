import { App, PluginSettingTab, Setting } from "obsidian";
import type HistoryWaterfallPlugin from "./main";

export class HistoryWaterfallSettingTab extends PluginSettingTab {
  plugin: HistoryWaterfallPlugin;

  constructor(app: App, plugin: HistoryWaterfallPlugin) {
    super(app, plugin);
    this.plugin = plugin;
  }

  display(): void {
    const { containerEl } = this;
    containerEl.empty();

    containerEl.createEl("h2", { text: "历史瀑布流设置" });

    new Setting(containerEl)
      .setName("事件源")
      .setDesc(
        "填写一个笔记（.md 文件）或文件夹路径。插件会把其中所有「## 日期 · 事件名」的二级标题渲染成时间轴节点。代码块内联的 source 会覆盖这里。"
      )
      .addText((text) =>
        text
          .setPlaceholder("例如：历史/中国历史事件.md")
          .setValue(this.plugin.settings.source)
          .onChange(async (value) => {
            this.plugin.settings.source = value.trim();
            await this.plugin.saveSettings();
          })
      );

    new Setting(containerEl)
      .setName("排序方向")
      .setDesc("从古到今，还是从今到古。代码块内联的 order 会覆盖这里。")
      .addDropdown((drop) =>
        drop
          .addOption("asc", "从古到今")
          .addOption("desc", "从今到古")
          .setValue(this.plugin.settings.order)
          .onChange(async (value) => {
            this.plugin.settings.order = value as "asc" | "desc";
            await this.plugin.saveSettings();
          })
      );

    new Setting(containerEl)
      .setName("默认展开描述")
      .setDesc("关闭后，事件卡片初始只显示标题，点击「展开」才看正文。")
      .addToggle((toggle) =>
        toggle
          .setValue(this.plugin.settings.expandByDefault)
          .onChange(async (value) => {
            this.plugin.settings.expandByDefault = value;
            await this.plugin.saveSettings();
          })
      );

    new Setting(containerEl)
      .setName("显示「打开原文」")
      .setDesc("在每张卡片底部显示一个跳回来源笔记的按钮。")
      .addToggle((toggle) =>
        toggle
          .setValue(this.plugin.settings.showSourceLink)
          .onChange(async (value) => {
            this.plugin.settings.showSourceLink = value;
            await this.plugin.saveSettings();
          })
      );

    new Setting(containerEl)
      .setName("轴线位置")
      .setDesc("居中轴在桌面端左右交替；靠左轴适合窄屏。手机端会自动切成左轴单列。")
      .addDropdown((drop) =>
        drop
          .addOption("center", "居中（桌面交替）")
          .addOption("left", "靠左（单列）")
          .setValue(this.plugin.settings.axisPosition)
          .onChange(async (value) => {
            this.plugin.settings.axisPosition = value as "center" | "left";
            await this.plugin.saveSettings();
          })
      );

    new Setting(containerEl)
      .setName("笔记格式速查")
      .setDesc(
        "在事件源笔记中这样写：## 1949年10月1日 · 开国大典 ；下一行开始写正文，直到下一个 ## 为止。行尾可加 #分类标签。也支持「公元前221年 · 秦统一六国」。"
      );
  }
}
