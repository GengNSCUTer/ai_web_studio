# OpenSandbox 运行手册

AI Web Studio 只运行一套沙箱执行协议。Web 负责授权、原文件版本和产物交付，`sandbox-worker` 使用 OpenSandbox 1.3.0 Python SDK，Web 和 Worker 都通过网络接口之外的业务数据库交换状态，只有 Worker 持有 OpenSandbox API 凭据。只有隔离执行环境内的 OpenSandbox 服务访问该环境自己的 Docker socket。

## 部署隔离

- 同一物理服务器可以使用独立的 KVM 虚拟机。也可将同样的服务部署在独立执行节点。执行环境需要 cgroup v2、Docker 的 `runsc` OCI Runtime，以及支持每容器可写层大小限制的文件系统。`overlay2` 需要 XFS 的 `pquota`。共享 Docker 使用 ext4 时，先准备独立执行环境再接单。
- 构建 `backend/sandbox/Dockerfile`，核验构建产物后用 digest 固定 Python 镜像。系统依赖扩充通过审核镜像发布，运行期间没有 pip 安装环节。固定上游 Server 和 execd 镜像 digest，使用 [OpenSandbox 1.3.0 发布说明](https://github.com/opensandbox-group/OpenSandbox/releases/tag/release-1.3.0) 核对兼容性。
- 沿用 `opensandbox.toml.example`。控制及数据面仅在私有接口提供。在同服务器的 KVM 上可以只转发一个本机回环端口，设置 `AIWS_OPENSANDBOX_SERVER_PROXY=1` 使用 SDK 服务代理，VM 内的 execd 端口也绑定 127.0.0.1。直连 Worker 时，请将 `publish_host`、Worker 主机与端口范围设为专有地址，并限制受信 Worker 的访问来源。
- gVisor 版本使用 [独立 VM 防火墙规则](opensandbox-vm.nft) 阻断 docker0 容器发起的流量。VM 本身可以拉取预批准镜像，容器无出网能力。关闭容器间通信，容器侧禁止主动访问宿主、同网段、管理面、外网和元数据服务。验证管理流量为受信服务发起，文件上传下载均成功。生产验证同时检查 gVisor 生效、`no-new-privileges`、非 root 脚本 UID、CPU/内存/进程数、磁盘以及执行期限。
- 将 `sandbox-worker.env.example` 中的地址、随机密钥、镜像 digest 和资源限额写入 Worker 专用的 `.runtime/opensandbox-worker.env`，文件权限为 `0600`。允许用 `AIWS_OPENSANDBOX_WORKER_ENV` 更换该文件路径。资源档位由 Worker 在就绪时发布，预览与领取校验同一配置。启动健康检查要求带 CPU、内存、磁盘配额的容器可启动并能以 UID 10001 执行命令。

### 2026-12-02 正式实例

当前实例的物理服务器上运行专用 KVM，来宾是 Alpine 3.24，配置和磁盘归档在宿主 `.runtime/opensandbox-vm/`，宿主管理容器名为 `aiws-opensandbox-vm`。Docker 数据盘独立使用 XFS 项目配额。宿主回环 `23180` 转发来宾管理接口，运行端口 `23122` 用于 SSH 维护。来宾通过 OpenRC 启动控制服务，并先检查防火墙规则和磁盘配额。PostgreSQL 35433、API 32007 和前端 32008 继续使用原服务。

当前验证包括来宾重启、隔离规则恢复、命令文件传输、Office 二进制和按命令 ID 恢复收集。正式应用执行了任务预览、批准与下载。GitHub 通过手工只读连通性测试，用户在工作台按账户配置自己的凭据。飞书 Docx 适配器测试通过，工作台仍需用户提供有文档读取权限的 `user_access_token` 才能上线连通性测试。

### Skill 市场审核账号

为审核员独立创建工作台账号，在 `backend/.env` 中将该账号的用户 ID 加入 `AIWS_PLUGIN_REVIEWERS` 逗号分隔名单，然后通过原 Supervisor 重启 `backend`。工作台以邮箱登录，审核入口位于 `/plugins`。作者只能撤回自己的发行，审核通过或驳回均由独立审核员完成。初始密码仅通过私有渠道交接。

正式实例已验证审核账号密码登录、批准其他作者的 Skill，以及普通账号审核和作者自审均被拒绝。

## 任务级会话升级

1. 确认现有 Supervisor、API、前端及 PostgreSQL 状态。在隔离环境核对代表性命令、PPTX/XLSX 下载、取消、Worker 接管和容器隔离。为所有要启用的运行档位准备固定摘要。
2. 暂停新任务入口，保持旧 Worker 运行到在跑任务结束。停止原 `sandbox-worker`，按同一恢复点备份 PostgreSQL 和整个 `UPLOAD_DIR`。迁移在旧协议仍有运行记录时会拒绝切换。
3. 在与应用一致的环境和上传目录下执行 `python -m scripts.migrate_database upgrade --backup-dir <备份目录>` 及 `python -m scripts.migrate_database check`，确认版本 `20261208_01`。从 `20261203_03` 升级时，先停止仍使用旧工具标识的 API、Agent Worker 和 Sandbox Worker，再执行迁移。迁移会合并工具权限，并更新审核快照及其版本锁。持有容器和命令 ID 的在途任务可由新版 Worker 接管。
4. 通过 `bash deploy/run_services.sh ctl` 更新原有 Worker、API、Agent Worker 与前端。Worker 专用配置设置 `AIWS_MANAGE_SANDBOX=true`，确保开机加载原 Worker。核对健康接口、`/plugins`、同会话多步与提交、取消和版本恢复。回退使用步骤 2 的数据库与私有文件备份。

## 执行与文件恢复

`/plugins` 与 `sandbox.execute` 走同一审批及执行协议。`sandbox.execute` 接受 `code`、`command`、`script` 三种执行类型。首次任务需要用户审批，同任务后续步骤可复用授权范围匹配的会话。Browser 和 stdio MCP 各自审批。授权原件映射到 `/work/in/`，任务会话在 `/work/workspace` 编辑，审核包位于 `/work/skill/`，将交付文件写入 `/work/out`。下载直接交付，保存到工作区另行确认。一次性任务和任务会话共用 OpenSandbox 容器、命令、文件与收集接口。

Worker 通过 SDK 原生 argv 接口指定执行身份、工作目录、后台执行和超时，并按游标读取 execd 日志。输入与工作副本准备使用 SDK 的创建目录、删除目录、移动和流式上传接口。容器内辅助脚本处理执行进程冻结、工作副本差量合并和受信产物收集。命令使用镜像内的 `prlimit` 维持文件大小上限。

Code Interpreter 1.3.0 的 Python Context 使用专用镜像和流式执行接口。当前 Kernel 通过后台命令保留命令 ID，并沿用非 root 身份和同会话文件收集合同。Kernel IPC 仍由会话脚本处理，输出走 execd 日志。Browser Relay 执行工作区凭据绑定和已批准的请求限制。

Worker 收到原生执行初始化事件即保存命令 ID，同时保留容器 ID、租约和绝对截止时间。新版 Worker 接管时读取原命令，旧任务从容器快照读取日志。派发状态不明的任务标记失败并回收容器，需要重新授权。取消、超时和内存失败时回收对应容器，之后从最近成功的工作副本恢复。空闲回收释放容器，用户可以继续原会话。会话超时、撤销或所属项目删除会登记快照清理。

指定 `session_id` 后，省略 `file_ids` 会沿用会话授权。显式传入时必须与原范围一致，Job 预览按原授权顺序展示文件。新建会话、需要审批的请求和已授权会话命令按用户分别计入滚动一小时窗口，默认限额为 6、20、120。活动会话和 Worker 并发额度同时生效。

下行正文分块写到 `UPLOAD_DIR/_sandbox_staging`，完成后通过原子写入交付。工作副本正文位于 `UPLOAD_DIR/_sandbox_workspace`，元数据在 PostgreSQL。正式提交读取变化文件并更新会话基线。已保存正文的二进制历史版本可以在工作区版本面板预览、审批和恢复。

`backend/sandbox/Dockerfile` 提供 `office`、`data`、`coding` 和 `browser` 档位。Office 是默认档位。Browser 使用精确域名及可选凭据映射，由 Worker 中继请求。项目维度监控见 `GET /api/plugins/sandbox/metrics?project_id=...`。运行配置见 `sandbox-worker.env.example`，实现与验收见 [264 OpenSandbox 流式文件与版本恢复](../docs/264_OpenSandbox流式文件与版本恢复_2026-12-03.md)。
