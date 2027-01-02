# OS 原语沙箱 profiles（LocalHardenedRunner）

本目录存放 LocalHardenedRunner（`webchat/sandbox/hardened.py`）随仓库版本化的
seatbelt SBPL profile，及 landlock 后端（`webchat/sandbox/landlock.py`，无
profile 文件）的语义说明。语义对齐借用清单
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

## landlock（Linux 回退：bwrap 缺失时的内核级备选；桩测试，未实测执行）

landlock 是内核级非特权访问控制（LSM，无需 root、无需安装用户态二进制），
实现于 `webchat/sandbox/landlock.py`（ctypes 直调 syscall，零 pip/npm 依赖）。
**选择链 fail-closed**：Linux 上 bwrap 二进制存在 → 首选；bwrap 缺失且内核
landlock ABI ≥ 4（内核 ≥ 6.7）→ 回退 landlock；两者皆不可 → 拒绝执行（不静默
回退无沙箱 local）。

实现要点（语义与 seatbelt/bwrap 同构，机制差异如下）：

- **机制**：landlock 是白名单模型（只有「允许」规则，没有 deny），无包装二进制
  ——父进程探测 ABI + 从 `/` 向下枚举构造规则，`Popen(preexec_fn=…)` 在子进程
  fork 后、exec 前施加（create_ruleset → add_rule×N → PR_SET_NO_NEW_PRIVS →
  restrict_self），任一步失败子进程拒绝 exec = fail-closed
- **可写面**：`WORKSPACE` / `TMPSPACE` / `DATASPACE` 三个参数路径各一条读写
  规则（含 REFER/TRUNCATE，挡跨层级搬移与越界截断）
- **只读面**：自 `/` 逐层枚举：不含特殊路径的子树整树只读放行（读文件/读目录/
  执行）；含凭据/可写面的子树不下钻不放规则 → **凭据 8 项**（与 seatbelt 同一
  `credential_deny_params` 清单）连列举都不可；可写面路径自身不进只读枚举
  （landlock 多层级规则取交集，重叠会压掉写权限）
- **网络**：脚本档托管 `BIND_TCP`/`CONNECT_TCP` 且不授任何端口规则 = TCP
  connect/bind 全拒；net 变体（pi 进程工厂）只托管 `BIND_TCP` = 不放行
  inbound/bind，`CONNECT_TCP` 不托管 = 出站放行（与 seatbelt net 档一致）
- **已知降级（P2 如实，选 landlock 即接受）**：
  ① 断网仅 TCP 语义——UDP 与 Unix socket 不在 landlock 网络控制面，弱于
  bwrap `--unshare-net` 与 seatbelt `deny network*`；
  ② 目录列举面更窄——`/` 与 `$HOME` 等含特殊路径的目录本身不可列举（深层
  文件读取不受影响）；
  ③ 无挂载隔离——全盘「只读」是访问位语义，文件系统仍然可见（与 seatbelt
  同档，弱于 bwrap bind mount 的不可见性）
- **测试态（P2 如实）**：本开发机是 macOS（probe ENOSYS），已交付纯逻辑单测
  （规则构造/位协商/选择逻辑/ syscall 序列桩测试，`test_sandbox_landlock.py`）；
  **真实 Linux 执行未实测**，上线前须在真实 Linux 宿主（内核 ≥ 6.7）跑与
  seatbelt 同构的语义用例——已与 bwrap 一并列为 Phase B-1 Linux 切换硬检查项

## 为什么 landlock 只做回退（历史裁决，仍成立）

landlock 是内核级非特权访问控制（LSM），无需 root、无需安装用户态二进制，
理论上比 bwrap 更贴合「不引依赖」约束。**当时未实现的三条理由**（实现后依然
成立，故 landlock 仅为回退档）：

1. landlock 规则集是「路径白名单 + 访问位」编程接口，需要 ctypes 直接调
   `landlock_create_ruleset`/`landlock_add_rule`/`landlock_restrict_self` 三个
   syscall 并处理 ABI 版本协商，实现面比 bwrap argv 拼接大一个量级（P8）；
2. bwrap 已覆盖同样语义（只读全盘 + 可写面 + 断网），且 Ubuntu/Debian/Fedora
   默认仓库即有；
3. landlock 不提供网络命名空间（网络控制只有 ABI v4 起的 TCP connect/bind
   位，UDP/Unix socket 不在控制面），bwrap 的 `--unshare-net` 一步到位。

fail-closed 链路在 `_select_backend`（Linux：bwrap → landlock → 拒绝，协议零
改动）；用户态被禁 user namespace 的环境（bwrap 前提不成立）即落在这条回退链上。

## 与借用清单的偏差（有意，P2 如实）

| 偏差 | 原因 |
|---|---|
| pi 档（net 变体）放行「系统临时目录可写」+ 出站网络 | pi 子进程要调 LLM API（网络）；unittest/pytest 在 worktree 外写临时文件是运行测试的硬需求 |
| 凭据路径 deny 列表是清单制（8 项）而非全 home 不可见 | OS 原语档无法做「不可见」（那是容器/VM 档）；deny 已覆盖最敏感的凭据存储（含 `.git-credentials` 与 `.config/gh`） |
| 脚本档 `HOME`/`TMPDIR` 由 local 契约钉在运行根内 | 与 LocalRunner/DockerRunner 的 in/out 语义兼容（换 runner 不改调用方，P6） |
| landlock 档断网仅 TCP（UDP/Unix socket 不受控）；含特殊路径的目录不可列举；ABI 门槛 ≥4（内核 ≥6.7） | landlock 控制面本身的能力边界；回退档接受此降级并 fail-closed（ABI 不足直接拒绝） |
