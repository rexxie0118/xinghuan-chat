# OS 原语沙箱 profiles（LocalHardenedRunner）

本目录存放 LocalHardenedRunner（`webchat/sandbox/hardened.py`）随仓库版本化的
seatbelt SBPL profile。语义对齐借用清单
`docs/research/2027-01-02-agent-ecosystem-comparison.md` §三-1（来源
`@yandy0725/pi-sandbox` 2.2.0 的声明式语义，只借设计不引代码）：

- **可写面**：三个参数路径 `WORKSPACE` / `TMPSPACE` / `DATASPACE`
- **只读面**：其余全盘可读；宿主凭据路径（`~/.ssh` `~/.gnupg` `~/.aws`
  `~/.config/gcloud` `~/.kube` `~/.netrc` `~/.git-credentials`
  `~/.config/gh`）显式不可读（P1）
- **网络**：脚本档默认断；net 变体（仅 pi 进程工厂用）只放出站
- **fail-closed**：二进制/profile 缺失、参数不全、平台不支持 → 拒绝执行，
  绝不静默回退到无沙箱的 `local`（显式回退开关 `WEBCHAT_SANDBOX=local`，仅限开发机）

## seatbelt（macOS，本机已实测）

- 二进制：`/usr/bin/sandbox-exec`（macOS 自带，无需安装）
- profile：本目录 `seatbelt-hardened.sb`（脚本档，网络全断）、
  `seatbelt-hardened-net.sb`（pi 档，出站放行，无 inbound/bind）
- 参数全部由 runner 以 `-D k=v` 传入（SBPL 不做字符串拼接，每个凭据路径一个参数）；
  缺参 = sandbox-exec 直接报错 = fail-closed
- 本机实测覆盖（`webchat/tests/test_sandbox_hardened.py::SeatbeltLiveTest`）：
  python/bash/node 三 runtime 在沙箱内写 artifact、越界写被拒、网络连接被拒、
  系统文件只读可读、`~/.ssh` 拒读、code_mode 回调 pipe 正常、net 档回环出站实收

已知边界（P2 如实）：`(allow file-read*)` 是全盘只读语义——脚本**能读**宿主
大部分文件（除凭据 deny 列表），只是不能写、不能联网。这是「OS 原语一档」的
设计位置：比无沙箱 `local` 强一档（写最小化 + 断网 + 凭据拒读），弱于未来
Docker/K8s 档的文件系统不可见性。执行面用 `process-exec*`（未收敛到二进制
白名单）——python/node/bash 及其子进程要能正常启动，白名单是容器档的职责。

## bwrap（Linux，首选；桩测试，未实测执行）

- 二进制：`bwrap`（bubblewrap，多数发行版 `apt install bubblewrap` / `dnf install bubblewrap`）
- 语义：`--ro-bind / /` 全盘只读 → `--bind` 叠加 workspace/tmp/data 可写 →
  `--unshare-net` 断网（独立 net namespace，仅 loopback 且 down）；
  `--die-with-parent` + `--new-session` 防孤儿/终端残留
- argv 构造在 `hardened.py::_bwrap_command`，纯结构契约已测试
  （`test_sandbox_hardened.py::BwrapArgvContractTest`）
- **未实测（P2 如实标注）**：本开发机是 macOS，无 bwrap 宿主；上线 Linux 前
  应在真实 Linux 宿主跑一遍与 seatbelt 同构的语义用例（可移植
  `SeatbeltLiveTest` 的五个断言：写 in/out、越界写拒、网络断、系统只读、凭据拒）

## landlock（Linux 备选：仅文档说明，未实现）

landlock 是内核级非特权访问控制（LSM，内核 ≥ 5.13），无需 root、无需安装
用户态二进制，理论上比 bwrap 更贴合「不引依赖」约束。**当前未实现**，原因：

1. landlock 规则集是「路径白名单 + 访问位」编程接口，需要 ctypes 直接调
   `landlock_create_ruleset`/`landlock_add_rule`/`landlock_restrict_self` 三个
   syscall 并处理 ABI 版本协商，实现面比 bwrap argv 拼接大一个量级（P8）；
2. bwrap 已覆盖同样语义（只读全盘 + 可写面 + 断网），且 Ubuntu/Debian/Fedora
   默认仓库即有；
3. landlock 不提供网络命名空间（网络控制仍需另配），bwrap 的 `--unshare-net`
   一步到位。

若未来 Linux 部署环境禁用 user namespace（bwrap 前提），再实现 landlock 档：
fail-closed 链路已在 `_select_backend` 预留（新增 key 即可，协议零改动）。

## 与借用清单的偏差（有意，P2 如实）

| 偏差 | 原因 |
|---|---|
| pi 档（net 变体）放行「系统临时目录可写」+ 出站网络 | pi 子进程要调 LLM API（网络）；unittest/pytest 在 worktree 外写临时文件是运行测试的硬需求 |
| 凭据路径 deny 列表是清单制（8 项）而非全 home 不可见 | OS 原语档无法做「不可见」（那是容器/VM 档）；deny 已覆盖最敏感的凭据存储（含 `.git-credentials` 与 `.config/gh`） |
| 脚本档 `HOME`/`TMPDIR` 由 local 契约钉在运行根内 | 与 LocalRunner/DockerRunner 的 in/out 语义兼容（换 runner 不改调用方，P6） |
