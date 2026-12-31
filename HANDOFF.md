# HANDOFF · 星环 Chat 进展归档（2026-12-21，交接任意 agent）

> 写给接手的 agent（任意：Codex、pi、Claude…）：本文件是 **v55–v59 全部进展 + 运维现状 + 待办** 的一站式归档。
> 读完后你应该能不问任何问题地继续开发。人（Rex）只负责两件事：**写任务规格、审 diff**。
>
> **必读（在本文之前）**：[PRINCIPLES.md](PRINCIPLES.md)（P1–P10 决策规则，权衡冲突时按序裁决）
> 与 [GOALS.md](GOALS.md)（成功度量）。文档/迭代验收清单见 `webchat/docs/README.md`——
> 动架构的提交必须带图并更新 current-architecture。

---

## 1. 项目一句话

**星环 Chat**：企业知识库问答 + Agent 平台（FastAPI + SQLite，单机部署，Cloudflare Tunnel 公网暴露），
具备**自我迭代闭环**——GLM/DeepSeek 驱动的 mini agent 能在隔离 worktree 里自主实现 backlog 任务，
过测试门禁后由人工审 diff 合并。架构版本号 v55（mini agent）→ v59（DeepSeek provider），见 `webchat/docs/manifest.json`。

## 2. 运行拓扑（launchd，用户 gui/501）

| 服务 | plist | 端口 | 说明 |
|---|---|---|---|
| `com.xinghuan.chat` | `~/Library/LaunchAgents/com.xinghuan.chat.plist` | 127.0.0.1:8787 | 主服务 `python -m webchat` |
| `com.xinghuan.idp` | 同目录 | 127.0.0.1:9200 | OIDC IdP（`webchat.oidc_idp`） |
| `com.xinghuan.tunnel` | 同目录 | — | `cloudflared tunnel --protocol http2 run` |

- 公网：`chat.rexob.dpdns.org` → 8787；`idp.rexob.dpdns.org` → 9200；`ssh.rexob.dpdns.org` → 22
- 隧道 ID：`e25a9468-2816-49fe-a7c9-a5c2b2d0f046`，ingress 见 `~/.cloudflared/config.yml`
- **`~/.cloudflared/cert.pem` 已存在（有 DNS 管理权限）**：DNS 记录丢了可直接
  `cloudflared tunnel route dns -f <tunnel-id> <hostname>` 自动重建，无需人工

### 重启 / 验证

```bash
launchctl bootout gui/501/com.xinghuan.chat; sleep 2
launchctl bootstrap gui/501 ~/Library/LaunchAgents/com.xinghuan.chat.plist
curl -s http://127.0.0.1:8787/api/health | head -c 200   # 健康（注意不是 /healthz，404 是正常）
tail -f data/logs/chat.err.log                            # stderr 日志（launchd StandardErrorPath）
```

## 3. Provider 现状（v59，今日切换）

**chat = DeepSeek，embedding = mock hash**（无任何云家有免费 embedding：智谱 1113 无余额，DeepSeek 无 /embeddings 接口）。

```jsonc
// webchat/kb.config.local.json（已 gitignore，不含密钥）
{ "provider": {
    "kind": "openai-compatible",
    "base_url": "https://api.deepseek.com/v1",
    "api_key_env": "DEEPSEEK_API_KEY",
    "chat_model": "deepseek-chat",     // 实际路由 deepseek-flash
    "embedding_kind": "mock"           // v57 加的能力：真 chat + mock 向量
} }
```

- **密钥只在两处**：`~/.zshrc`（shell）+ launchd plist EnvironmentVariables（服务）。git 里零密钥。
- **GLM fallback**：`ZHIPU_API_KEY` 仍在 env。切回 GLM = 改 3 字段（base_url → `https://open.bigmodel.cn/api/paas/v4`、api_key_env → `ZHIPU_API_KEY`、chat_model → `glm-4.6`）+ 恢复 `chat_extra.thinking: {"type":"disabled"}`（glm-4.6 是思考模型，不关会把 max_tokens 烧光导致空回复）。
- DeepSeek 账号余额约 ¥8（会变）：`curl -s api.deepseek.com/user/balance -H "Authorization: Bearer $DEEPSEEK_API_KEY"`。
- 代码路径：`kb/providers/__init__.py::build_provider`（embedding_kind 覆盖在 v57 加入）；`webchat/knowledge.py` 里另有 `kind:"deepseek"` 一等路径（会关闭 LLM extraction，**未启用**，保持通用路径一致行为）。

**性能对比（v58 GLM vs v59 DeepSeek，同任务）**：mini agent 5 步 64s+两次失败 vs **2 步 0.9s 一次跑通**；RAG 1.7s 带引用。

## 4. 自主迭代闭环（今天的核心成果）

回路：`backlog 任务 → GLM/DeepSeek mini agent 在隔离 worktree 实现 → selfiter 五闸门（176 项测试）→ 分支 commit → 人工审 diff → 合并 main`。

- 引擎：`webchat/mini_agent.py`（mini-swe-agent 风格：线性消息史 + bash 工具 + `FINAL:` 终止，轨迹全量落盘 `webchat/data/runs/<run_id>/trajectory.json`）
- 实现者 + 驱动代码在 `webchat/selfiter.py`（v58 加入 MiniAgentImplementer）
- **首次自主完成的任务**：中文 KB 检索评测 v1（commit `874b6b0`，83 行，5 步 64s）——`webchat/evals_kb_cn.py` + 测试

### 三次跑出来的硬教训（写任务指令时必须遵守）

1. **思考模型必须关 thinking**（GLM `chat_extra`；DeepSeek 无此问题）——否则 reasoning 烧光 token、content 为空、格式错误退出
2. **指令必须明令禁止 git 写操作**（模型会自作主张 `git stash`）
3. **只允许跑自己写的测试文件**——循环里跑全量套件会触发嵌套轨道测试 + 并发 sqlite → `disk I/O error` 连环炸，烧光步数（GATE_ENV 只有真门禁才设置）

## 5. 知识库评测基线（`webchat/evals_kb_cn.py`，10 条中文制度查询）

```
hr:      hit_rate=0.8  mrr=0.75   ← 主场
common:  0.2   engineering: 0.2   product: 0.0（部门隔离生效，非 bug）
```

两个真实产品问题（评测工具自己发现的）：
1. **路由缺陷**：产品部用户问 HR 问题默认路由到产品库 → 全灭。GLM 正确弃答（不编造）但体验差 → v60 待修
2. **文档覆盖缺口**：HR 库缺「会议室预定」「加班调休」；common 库缺高频 HR 制度文档

## 6. 已知坑（运维）

- **公网依赖 Shadowrocket**（fake-IP 模式）：网络闪断后 cloudflared 会缓存 198.18.0.x 假 IP 死循环 → `launchctl bootout/bootstrap com.xinghuan.tunnel` 重启即恢复（症状：530/1033）
- **git push 对 GitHub 间歇性 <1KB/s**（CN 链路抖动）：直接重试；慢速保护别设太激进
- **admin 密码已改**（非种子值；`WEBCHAT_SEED_DEMO_USERS=0`）。本地 e2e 用现成 session cookie：`/tmp/glm_e2e.jar` 里的 `wc_session`（curl 格式 `#HttpOnly_` 前缀，Python 用需剥掉；会过期，过期则要 Rex 重新登录导出）
- macOS DNS 负缓存按记录类型缓存，过期最长 1800s；`sudo killall -HUP mDNSResponder` 可强刷（需密码）
- 仓库里 `webchat/data/`（sqlite、runs 轨迹）是运行时数据，勿提交

## 7. 待办 v60（按优先级）

1. **成本护栏**：DeepSeek 余额有限而 selfiter 自主跑持续消耗 → mini 循环 / selfiter 加 token 配额上限 + 低余额告警（错误码 429/402 处理）
2. **本地 embedder**：bge-small ONNX（或 macOS NLEmbedding）替换 mock 向量，零成本与云解耦；接口对齐 `kb/providers/base.py` 的 Embedder，dim 不必 256（换后需重建 KB 索引）
3. **KB 路由策略**：跨部门查询的检索/路由（评测暴露的最痛问题）
4. 小项：`kind:"deepseek"` 路径与通用路径行为对齐决策；token 用量进 audit/meta（成本计量）

> 每完成一项：写迭代文档 `webchat/docs/iterations/YYYY-MM-DD-NN.html` + 更新 `webchat/docs/manifest.json`（iterations 顶部插入 + architecture 追加；当前 arch 计数 60 / v59）+ commit + push。

## 8. 安全红线

- **任何 key 不进 git、不进文档、不回显**（只用指纹/长度核对）。交接当天 DeepSeek key 曾明文出现在聊天记录里，建议近期轮换
- `kb.config.local.json`、plist 均不入库（plist 在 `~/Library/LaunchAgents/`，仓库外）
- 提交前 `git show HEAD | grep -cE "sk-[a-f0-9]{32}|[0-9a-f]{32}\.[A-Za-z0-9]{16}"` 应为 0

## 9. 接手 Agent 快速上手

```bash
cd /Users/mac/code/xinghuan-chat
.venv/bin/python -m unittest discover -s webchat/tests -q   # 176 项，~52s，须全绿
git log --oneline -10                                        # 今日进展见下
open webchat/docs/manifest.json                              # 迭代史 + 架构图索引
```

**今日 commits（v55→v59 全部已推送 origin/main）**：

```
60a4bd1 docs: v59 — switch chat to DeepSeek (deepseek-flash), e2e verified
931f228 docs: v58 — first autonomous backlog task (KB eval v1) + baseline insights
874b6b0 selfiter: 中文 KB 检索评测 v1（backlog P1）          ← 星环自主实现
1bac70c fix: provider chat_extra (disable GLM thinking) + mini loop token budget
fe720d4 feat: mini-agent implementer for selfiter track (v58 prep)
2509f50 feat: GLM hybrid provider — real chat with mock embedding fallback (v57)
e515a48 feat: self-iteration safety track (v56)
de15d34 feat: mini bash-loop agent engine (v55)
```

关键文件速查：provider `kb/providers/{__init__,openai_compat,mock}.py` · 装配 `webchat/knowledge.py` · mini 循环 `webchat/mini_agent.py` · 自主轨道 `webchat/selfiter.py` · 本地配置 `webchat/kb.config.local.json` · KB 数据 `webchat/data/kb_*.sqlite3` · 轨迹 `webchat/data/runs/`
