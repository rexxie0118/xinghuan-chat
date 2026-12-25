# 任务：xh-vault + xh-note——个人库（Obsidian vault）读写工具

> 背景：个人知识库是 526 篇 Obsidian 笔记（webchat/knowledge-personal/personal，含
> 9,465 个 [[双链]]）。现有 RAG 是快路径；深度问题的正解是让 agent 直接访问 vault 原文
> （实时、无分节失真、双链可跳）。本任务封装"读（search/read/links）+ 写（write）"闭环。
> 既有惯例参照：scripts/xh-web + webchat/webcli.py（weather|search|fetch）。

## 交付

1. **scripts/xh-vault**（薄入口）+ **webchat/vaultcli.py**（实现）：
   - `search <query> [--limit N]`：优先 ripgrep（`rg -n --no-heading`，无则 Python 逐文件
     兜底），输出 `相对路径:行号: 匹配行`；CJK 直接可用
   - `read <相对路径> [--heading <标题>]`：输出整篇或按 heading 截取的正文
   - `links <相对路径>`：解析该文件的 [[双链]]，输出出链目标 + 反链（rg 搜 `[[目标`）
   - `write --file <名.md> [--folder <子目录>] [--daily] [--append] [--frontmatter k=v ...]`
     `--content <文本或 - 从 stdin>`：新建/追加笔记；`--daily` 追加到今日日记
     （目录约定：<vault>/daily/YYYY-MM-DD.md，不存在则创建含 frontmatter）；
     默认带 frontmatter（title/date/source: xh-note）；**--append 才允许追加，
     已存在且无 --append/--force 时报错拒绝覆盖**
2. **安全（硬性）**：路径解析后必须在 vault root 内（resolve + startswith 检查，
   `../`、绝对路径、符号链接逃逸全部拒绝）；write 只在 vault 内；不回显任何密钥。
3. **vault root 解析**：默认 `webchat/knowledge-personal/personal`，可用 env
   `XH_VAULT_ROOT` 覆盖；在 CLI 里打印使用的 root（便于 agent 自报）。
4. **agent 接线**：webchat/mini_agent.py 的工具白名单提示行加入 xh-vault
   （一行改动，不动其他逻辑）。
5. **新鲜度说明写进交付**：xh-note 写入的文件会在下次服务重启入库时进入 RAG 索引
   （bootstrap re-ingest），vault 直读则立即生效。

## 边界

- 不动 kb/ 检索层、webchat/knowledge.py、ingest 管线；不改 RAG 行为
- mini_agent.py 只允许改工具白名单提示那一行
- vault 只读写 markdown（.md）；二进制拒绝

## 验收

1. 功能测试：search 命中真实笔记（用 vault 里真实文件，如"商鞅"）→ read 按标题截取 →
   links 出链/反链正确 → write 新建（frontmatter 正确）→ append → daily 追加；
   路径穿越（../、绝对路径、symlink）全部拒绝的用例
2. 全套测试绿（WEBCHAT_KB_CONFIG + KB_CONFIG 指向 webchat/kb.config.test.json）+
   secret scan 0；主仓库保持干净（嵌套 selfiter 门控要求）
3. 交付说明：三个只读子命令 + write 的真实输出样例各一份

## 环境提示

- 生产 PG：~/.config/xinghuan/pg-a1.dsn（勿回显勿入库）
- 套件 ~20-30 分钟（嵌套门控已调 2400s）；fastembed 模型已缓存
- 评测集 126 例在 webchat.evals_v2，如需跑质量基线
