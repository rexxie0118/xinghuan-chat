# 任务：三个薄 CLI——xh-kb + xh-time + xh-gh

> 惯例参照 scripts/xh-web + webchat/webcli.py。三个都是薄封装，每项都有现成内部
> 逻辑可复用，重点是安全边界与输出格式（agent 可读文本）。

## 交付

1. **scripts/xh-kb** + **webchat/kbcli.py**：
   - `search <query> [--kb <id>|--all] [--k N]`：走现有检索栈（Settings + KnowledgeRegistry，
     单库 retrieve / 多库 MultiKnowledgeService）——RLS 由现有连接的 app.kb_id 机制天然保持；
     输出每条：`kb_id | 标题 | heading_path | 前 120 字`（含 kb 标签）
   - `doc <文档标题>`：按标题取整篇正文（文档级，供 agent 深读）
   - 需要 env：WEBCHAT_KB_DB_URL + WEBCHAT_KB_CONFIG（默认 webchat/kb.config.local.json）；
     未配置时明确报错提示
2. **scripts/xh-time**（可内联在 xh-web 或独立 xh-time，二选一，独立更清晰）：
   - `now`：当前时间（含 ISO + 中文星期）
   - `plus <Nd|Nw|Nm>`：N 天/周/月后的日期与星期
   - `weekday <YYYY-MM-DD>`：星期几
   - `diff <YYYY-MM-DD>`：距今天数
   - 目的：消除 LLM 日期计算幻觉；时区固定 Asia/Shanghai
3. **scripts/xh-gh** + **webchat/ghcli.py**：
   - `fetch <github-url>`：复用 webchat/github_importer.parse_github_url 解析
     owner/repo/ref/path → 拼 raw.githubusercontent.com URL → HTTPS GET → 输出 markdown
     （>200KB 截断并注明）；仅 https、仅 github.com/raw.githubusercontent.com 域
   - `tree <github-url>`：用 GitHub API 列 path 下文件名清单（无 token 时匿名限速可接受，
     失败给出明确提示）

## 边界

- 不动检索层算法/knowledge.py 的融合逻辑；xh-kb 只调用现有 retrieve/retrieve_multi
- 不引入新依赖（urllib/标准库足够；不用 requests）
- 三个 CLI 均不回显密钥；错误输出到 stderr 并给非零退出码

## 验收

1. 功能测试：xh-kb search 对生产 PG 真实查询（"商鞅变法" 命中 personal 标签）、
   doc 取整篇；xh-time 四个子命令正确性（含闰年/月末边界）；xh-gh fetch 真实
   skill 仓库 URL（截断路径也要测）；域白名单拒绝外域的用例
2. 全套测试绿（WEBCHAT_KB_CONFIG + KB_CONFIG 指向 webchat/kb.config.test.json）+
   secret scan 0；主仓库保持干净
3. 交付说明：每个子命令一条真实输出样例

## 环境提示

- 生产 PG：~/.config/xinghuan/pg-a1.dsn（勿回显勿入库）
- 套件 ~20-30 分钟（嵌套门控已调 2400s）；fastembed 模型已缓存
