/** 一个历史事件节点。所有入口共用此结构。 */
export interface HistoryEvent {
  /** 稳定唯一 id，用于折叠状态等 */
  id: string;
  /** 原始日期文字，如 "公元前221年" / "1949年10月1日" */
  dateLabel: string;
  /** 用于排序的数值：公元后为正，公元前为负 */
  sortKey: number;
  /** 事件标题 */
  title: string;
  /** Markdown 格式的正文描述 */
  description: string;
  /** 来源笔记路径 */
  sourcePath: string;
  /** 事件标题在原文件中的行号（从 0 开始） */
  lineNumber: number;
  /** 可选分类（标题行尾的 #tag） */
  category?: string;
}

/** 插件设置 */
export interface HistoryWaterfallSettings {
  /** 事件源：单个 .md 文件路径或文件夹路径 */
  source: string;
  /** 排序：asc 从古到今，desc 从今到古 */
  order: "asc" | "desc";
  /** 卡片是否默认展开描述 */
  expandByDefault: boolean;
  /** 是否在卡片上显示来源笔记链接 */
  showSourceLink: boolean;
  /** 轴线位置：center 居中（桌面交替），left 始终靠左 */
  axisPosition: "center" | "left";
}

export const DEFAULT_SETTINGS: HistoryWaterfallSettings = {
  source: "",
  order: "asc",
  expandByDefault: true,
  showSourceLink: true,
  axisPosition: "center",
};

/** 代码块内联配置，会覆盖全局设置 */
export interface BlockOptions {
  source?: string;
  order?: "asc" | "desc";
  expand?: boolean;
  axis?: "center" | "left";
}
