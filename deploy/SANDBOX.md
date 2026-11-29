# 独立脚本沙箱部署

2026-11-29：[253 自适应 Agent 与 Docker 执行器](../docs/253_自适应Agent与插件市场及Docker执行器_2026-11-29.md)。Docker 已接入通用 Python 标准库任务，容器预检核对实际 Python 版本、seccomp、非 root 身份和 cgroup 限额，并检查通用 Python 的子进程和网络限制。新任务优先选择通过预检的 Docker，批准后继续使用预览时固定的后端。当前主机仍是 rootful Docker 和 cgroup v1，Docker 路线需要独立的 Rootless Worker 环境实测。现有 Bubblewrap 继续处理已选定的离线任务。

2026-11-17新增：[236通用Python](../docs/236_通用Python沙箱与模型工具接入_2026-11-17.md)已接入预览/逐次批准/独立Worker及模型准备和查询工具；不再逐业务注册脚本。需要单独准备Python3.12运行时，见236部署命令；不挂载业务venv。当前仍离线、单进程、只读文件系统与文本产物，不是Shell和通用可写容器。

2026-11-17当前：已实现[235 Bubblewrap离线审核脚本](../docs/235_Bubblewrap离线审核脚本沙箱_2026-11-17.md)。Supervisor角色`sandbox-worker`明确选择bubblewrap、默认不自启，本机已启动。仅离线单进程、审核资料清单，采用seccomp+rlimit及只读挂载，产物从有界stdout验证后入库。它不是下文Docker方案的降级模式；Docker的独立账号、cgroup和socket检查原样保留。原生方案不声称独立系统账号/cgroup配额或任意恶意代码防护。

2026-11-17前期环境证据：本机Bubblewrap 0.4.0最小离线隔离探测见[234环境探测](../docs/234_P0B沙箱环境可行性探测_2026-11-17.md)。当时执行尚未开放，后续限定脚本验收已由235补齐；这不代表下述Rootless Docker条件已满足，也不授权放宽Docker检查。

该组件运行仓库审核的脚本和逐次确认的离线 Python。容器只取得本次授权的资料副本。脚本产物通过文本和大小校验后可由用户保存为工作区草稿。

当前服务器尚不能真实启用：缺少 `newuidmap/newgidmap`，没有独立 Worker 系统账号和 Rootless socket，CPU/内存/pids 控制器仍在 cgroup v1 下。禁止将 `/var/run/docker.sock` 交给 Web，禁止临时改为宿主 Python 执行。

## 2026-10-28 再次实机检查

| 检查项 | 实际结果 | 对验收的影响 |
| --- | --- | --- |
| 当前运行身份 | `ligengnan`，UID 1007，与 Web 相同 | 不能充当独立沙箱 Worker |
| 独立账号 | `getent passwd aiws-sandbox` 无结果 | 需管理员创建并配置，不能伪造 `AIWS_WEB_UID` 绕过检查 |
| UID/GID 映射程序 | `newuidmap/newgidmap` 均不存在；RootlessKit 实际启动失败 | 下载到用户目录也不能获得必要的宿主权限，需安装系统 uidmap |
| 宿主 Docker | `/var/run/docker.sock` 为 root/docker 所有；当前用户访问返回 permission denied | 不使用该服务，更不能修改共享 socket 权限 |
| Rootless socket | 当前用户运行目录未发现 Docker socket | 尚无可测试的独立 daemon |
| cgroup | 混合挂载：v2 位于 `/sys/fs/cgroup/unified`，但其中 `cgroup.controllers` 为空；cpu/memory/pids 均在 v1 挂载 | 仅看到 cgroup2 目录并不代表资源限制可用；必须提供实际具备控制器的 v2 环境 |
| 管理权限 | `sudo -n -l` 返回需要密码 | 当前自动化会话不能创建系统账号、安装系统映射程序或变更 cgroup |

当前用户的 user systemd 已有 Delegate=yes，但这不能把 v1 控制器自动转换为 v2；因此不是只补一个文件或重启 Worker 就能解决。未修改内核参数、启动项、共享 Docker 或系统账号，也未重启服务器。

管理员需要先完成三项宿主准备：安装发行版提供的 uidmap；创建独立非 root Worker 账号并配置 subuid/subgid；提供 CPU/memory/pids 控制器可委派的 cgroup v2 环境。共享服务器如需切换启动参数或重启，必须由管理员评估现有 Docker 与其他项目影响；也可以提供一台已具备这些条件的独立测试机。宿主准备完成后，项目侧继续负责部署 Rootless daemon、固定镜像、Worker 和真实业务验收，无需把管理员密码或业务密钥写进聊天。

真实验收完成的标准是：在同一个有效隔离环境内，实际跑通文件授权→容器执行→产物检查→确认保存，并验证资源、网络、超时和失联失败场景。当前阻断检查通过不等于这些真实容器场景通过。

## 部署顺序

1. 运维创建独立非 root Worker 账号，配置 subuid/subgid、`newuidmap/newgidmap`、RootlessKit/slirp4netns、cgroup v2 资源委派。Web 与该账号不同 UID，不能访问其运行目录或 socket。
2. 使用独立 Rootless Docker；RootlessKit 必须带 `--disable-host-loopback`。socket 仅 Worker 所有，权限 0600；不开放 TCP Docker API，不共享给 Web。Worker 会检查以上条件以及 CPU、memory、pids 限制和 seccomp；任何一项缺失立即退出。
3. 从已核对 digest 且提供 `libseccomp.so.2` 的 Python 3.12 官方基础镜像构建 `backend/sandbox/Dockerfile`，不从浮动标签隐式拉取；扫描并记录审核产物。将最终镜像存为带 sha256 digest 的本地镜像引用，运行参数 `--pull=never` 不自动更新。
4. 按 `sandbox-worker.env.example` 为独立账号设置 Web UID、Rootless socket 和固定镜像引用。数据库凭据由 Worker 单独配置，最小化数据库权限；这些环境不进入容器，也不进入 Web 配置。
5. 在该账号的进程管理器执行：`PYTHONPATH=backend python -m scripts.run_sandbox_worker`（工作目录为项目 backend 时省略 PYTHONPATH）。Web 的 Supervisor 不包含此服务，避免同账号假隔离。Worker 每 5 秒更新健康状态；30 秒无就绪心跳后，Web 立即停止接受新任务确认。
6. 在独立环境跑真实验证后才能宣布沙箱上线：选择文件、两阶段授权、执行、输出检查、保存新草稿；测试直接联网失败、非授权域名/重定向/内网 DNS 拒绝、超时、输出洪泛、进程/内存耗尽、Worker 崩溃与旧结果拒绝入库。当前单测不能替代这些验证。

## 数据与执行边界

Web API 仅保存授权计划与队列状态，不导入 `sandbox.runner`。Worker 从数据库领取；容器只收到审核脚本和授权文件的正文副本，不挂载用户目录、数据库、Redis、模型凭据、宿主环境或 Docker socket。复制的输入只读，根目录只读，临时目录采用限额 tmpfs；每任务销毁容器与网络。当前参数为单任务 CPU 1、256 MiB 内存、64 个进程、脚本 45 秒、stdout 1 MiB、输入 8 MiB、导入产物 8 MiB；代理单独有同等容器资源限制。依赖安装环境也有相同限额，大型依赖会明确失败。

任务默认 `--network=none`；需联网时只连内部网络。独立出口代理连出口网络，任务禁用外部 DNS，仅能使用代理 IP。代理只接受用户授权的完整域名和 HTTPS 443；每次 CONNECT 解析并检查所有 IP，再直连检查后的 IP，域名重定向需重新授权，内网/本机/保留地址拒绝。没有 host 网络和任意 HTTP 写工具。容器隔离和域名控制仍不能证明能安全运行任意恶意程序，联网与动态依赖仅面向审核脚本。通用 Python 保持离线。

## 依赖授权

1. 用户在预览看到直接依赖 `包名==版本`、安装阶段域名 PyPI/files.pythonhosted.org、任务阶段域名及授权文件。
2. 初次批准后，只在不含资料的安装解析容器运行 pip 的 binary-only dry-run；完整传递依赖、精确版本、wheel URL 和摘要返回 `awaiting_dependency_approval`。
3. 用户第二次批准后，重新检查插件版本和授权脚本，安装容器仅从已审核官方包源下载已确认 wheel，校验 SHA256，再 `--no-index --require-hashes` 安装；不接受 Git、直接 URL、sdist、可编辑依赖或系统包，不在任务期间自行安装。
4. 任务只拿到安装好的只读依赖副本；安装失败终止，不减少检查。首个可选实例是资料清单的 `tabulate==0.9.0`。

## 产物与恢复

PID 1 等待脚本完成后保留 tmpfs 一小段时间，让 Worker 在容器仍运行时提取产物；不能等容器退出后再复制 tmpfs。归档拒绝路径穿越、链接、设备文件、嵌套目录、非文本、超量产物和程序文件。验证后存为用户作用域的任务产物；用户再显式选择保存为工作区新草稿，不能覆盖已有文件。

任务租约 180 秒，写回核对 owner/version/expiry，并重新核验插件仍在项目启用、版本未变化。过期任务标记 failed，不自动无限重试；用户重新预览后再创建新任务。不能宣传为任意 Python 状态 checkpoint 或自动恢复执行到某一行。
