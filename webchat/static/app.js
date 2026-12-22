/* 星环 Chat — vanilla ES2020 front end. No build step, no external deps. */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const state = {
    meta: null,
    user: null,
    conversations: [],
    activeId: null,
    kbs: [],
    kbId: null,
    defaultKb: null,
    agents: [],
    agentId: null,
    messages: [],
    mode: "agent",
    live: false,
    sending: false,
    citations: [],
    graph: null,
    graphQuery: false,
    graphTransform: { x: 0, y: 0, k: 1 },
    overview: null,
    panelView: "graph",
    search: "",
    authView: "login",
  };

  const TYPE_COLORS = {
    项目: "#8ca6ff",
    人物: "#67e8d5",
    系统: "#f4c47a",
    数据: "#c4a7ff",
    组织: "#ff9f9f",
    文档: "#82c8ff",
    流程: "#a7e38a",
    决策: "#ffb86b",
    事件: "#ff8fb1",
    概念: "#9aa7bd",
  };

  class ApiError extends Error {
    constructor(message, status, data) {
      super(message);
      this.status = status;
      this.data = data;
    }
  }

  /* --------------------------------------------------------------- api */
  async function api(path, opts = {}) {
    const headers = { Accept: "application/json", ...(opts.headers || {}) };
    let body = opts.body;
    if (body && typeof body !== "string") {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(path, {
        ...opts,
        body,
        headers,
        credentials: "same-origin",
      });
    } catch (err) {
      throw new ApiError("网络连接失败，请确认服务仍在运行", 0, null);
    }
    let data = null;
    const text = await res.text();
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = { detail: text.slice(0, 300) };
      }
    }
    if (!res.ok) {
      let message = "请求失败";
      if (data && Array.isArray(data.detail)) {
        message = data.detail.map((d) => d.msg || String(d)).join("；");
      } else if (data && data.detail) {
        message = String(data.detail);
      } else if (res.status === 401) {
        message = "请先登录";
      }
      throw new ApiError(message, res.status, data);
    }
    return data;
  }

  /* ------------------------------------------------------------- utils */
  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  function truncate(text, n) {
    const value = String(text ?? "");
    return value.length > n ? value.slice(0, n - 1) + "…" : value;
  }

  function formatNumber(value) {
    return new Intl.NumberFormat("zh-CN").format(Number(value) || 0);
  }

  function timeLabel(isoString) {
    if (!isoString) return "";
    const date = new Date(isoString);
    if (Number.isNaN(date.getTime())) return "";
    const now = new Date();
    const sameDay = date.toDateString() === now.toDateString();
    return sameDay
      ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
      : date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
  }

  function dayGroup(isoString) {
    if (!isoString) return "更早";
    const date = new Date(isoString);
    const now = new Date();
    const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const startYesterday = new Date(startToday.getTime() - 86400000);
    if (date >= startToday) return "今天";
    if (date >= startYesterday) return "昨天";
    return "更早";
  }

  let toastTimer = null;
  function toast(message, kind = "") {
    const el = $("#toast");
    el.textContent = message;
    el.className = "toast show" + (kind ? " " + kind : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.className = "toast" + (kind ? " " + kind : "");
    }, 3200);
  }

  function showError(el, message) {
    el.textContent = message;
    el.hidden = false;
  }

  /* ------------------------------------------------------------ markdown */
  function renderInline(raw) {
    let text = escapeHtml(raw);
    text = text.replace(/`([^`]+)`/g, "<code>$1</code>");
    text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    text = text.replace(
      /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>'
    );
    text = text.replace(
      /\[(\d{1,2})\]/g,
      '<button type="button" class="citation-ref" data-cite="$1" title="查看引用 $1">$1</button>'
    );
    return text;
  }

  function renderMarkdown(source) {
    const text = String(source || "").replace(/\r\n/g, "\n");
    const lines = text.split("\n");
    let html = "";
    let paragraph = [];
    let listType = null;
    let code = null;

    const flushParagraph = () => {
      if (!paragraph.length) return;
      html += `<p>${renderInline(paragraph.join(" "))}</p>`;
      paragraph = [];
    };
    const closeList = () => {
      if (listType) {
        html += `</${listType}>`;
        listType = null;
      }
    };
    const openList = (type) => {
      if (listType === type) return;
      closeList();
      html += `<${type}>`;
      listType = type;
    };

    for (const line of lines) {
      if (code !== null) {
        if (/^```/.test(line.trim())) {
          html += `<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`;
          code = null;
        } else {
          code.push(line);
        }
        continue;
      }
      if (/^```/.test(line.trim())) {
        flushParagraph();
        closeList();
        code = [];
        continue;
      }
      if (!line.trim()) {
        flushParagraph();
        closeList();
        continue;
      }
      const heading = line.match(/^(#{1,4})\s+(.+)$/);
      if (heading) {
        flushParagraph();
        closeList();
        const level = heading[1].length;
        html += `<h${level}>${renderInline(heading[2])}</h${level}>`;
        continue;
      }
      if (/^\s*([-*_])\1{2,}\s*$/.test(line)) {
        flushParagraph();
        closeList();
        html += "<hr>";
        continue;
      }
      const quote = line.match(/^>\s?(.*)$/);
      if (quote) {
        flushParagraph();
        closeList();
        html += `<blockquote>${renderInline(quote[1])}</blockquote>`;
        continue;
      }
      const ul = line.match(/^\s*[-*+]\s+(.+)$/);
      if (ul) {
        flushParagraph();
        openList("ul");
        html += `<li>${renderInline(ul[1])}</li>`;
        continue;
      }
      const ol = line.match(/^\s*\d+\.\s+(.+)$/);
      if (ol) {
        flushParagraph();
        openList("ol");
        html += `<li>${renderInline(ol[1])}</li>`;
        continue;
      }
      closeList();
      paragraph.push(line.trim());
    }
    if (code !== null) {
      html += `<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`;
    }
    flushParagraph();
    closeList();
    return html || "<p></p>";
  }

  /* --------------------------------------------------------------- auth */
  function applyTheme(theme) {
    // HSBC 主题为浅色设计：强制 light，忽略历史 localStorage 的 dark
    const next = "light";
    document.documentElement.dataset.theme = next;
    try {
      localStorage.setItem("webchat-theme", next);
    } catch (e) {}
    const label = $(".theme-label");
)();
