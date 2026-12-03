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

## 升级和验收

1. 先用测试数据验收 VM 上的命令、PDF 或表格文件输入、PPTX/XLSX 下载、取消以及退出后的回收。验证出网拒绝和发起方必须为管理面，记录后再切换。
2. 确认项目的原 Supervisor、API、前端和数据库状态。暂停旧沙箱接单，等待在跑任务完成，按部署手册备份 PostgreSQL 和私有上传目录。
3. 应用 `20261202_01`。该迁移保留已终态任务和原有下载数据，旧运行时非终态任务变为失败，理由为需要重新预览并确认。Agent Worker 轮询等待状态时自动收口关联的 Chat。
4. 通过 `bash deploy/run_services.sh ctl reread` 和 `ctl update` 加载新 Worker 命令，启动现有 `sandbox-worker`，重启需加载代码的应用角色。正式启用后在托管服务环境设置 `AIWS_MANAGE_SANDBOX=true`，以便开机运行。检查 `GET /api/plugins/sandbox/status` 和 `/plugins` 的实际授权、下载与保存。遇到异常先停止该 Worker，已排队的任务保留审批边界。

## 执行与恢复

`/plugins` 和 `sandbox.python.execute` 使用同一预览/确认接口。当前项目中的授权原件以 `/work/in/01-文件名` 形式提供，已审核的 Skill 脚本可访问 `/work/skill/` 的同版本资源。将文件输出到 `/work/out`，日志写标准输出。支持 Markdown、文本、JSON、CSV、PNG、PDF、DOCX、PPTX 和 XLSX。下载不会修改工作区，保存是单独的确认操作。

Worker 持久化容器与命令的 ID。接管者能核对已有命令结果时只收集产物，派发状态不明时要求重新授权。成功文件以引用保存在数据库，正文在私有存储。任务终态及租约失效后回收远端容器，TTL 是独立的回收保障。项目删除会登记私有产物清理。

## 任务级会话升级

先按原流程备份数据库和私有文件，再迁移到 `20261203_02`。升级后重启原 Supervisor 托管的 API、Agent Worker 和 Sandbox Worker。前端完成构建后重启原 `frontend`。核对 Worker 就绪，验收同会话两步执行、取消、撤销、回收恢复与单独确认提交。

`backend/sandbox/Dockerfile` 提供 `office`、`data`、`coding`、`browser` target。按需在隔离 Docker 环境加载通过验收的镜像，再用对应的 `AIWS_OPENSANDBOX_IMAGE_*` 固定摘要。Office 是默认档位。Browser 需要另外配置精确域名和可选域名凭据映射。网页获取由 Worker 中继，VM 继续阻断容器直接出网。

任务授权会话有全局和账号容量，同一会话的命令串行，空闲仅释放容器。会话超时或撤销也清理工作副本。项目内可以通过 `GET /api/plugins/sandbox/metrics?project_id=...` 查看近 24 小时任务状态和最早排队时长。参数见 `sandbox-worker.env.example`，完整行为见 [262 Sandbox 任务会话与 Skill 运行环境](../docs/262_Sandbox任务会话与Skill运行环境_2026-12-03.md)。

升级前先备份 PostgreSQL 和私有上传目录，两者用同一个恢复点。新镜像移除旧一次性脚本，等待已派发的旧任务结束后再更换其镜像。工作副本继续使用 `UPLOAD_DIR`，其中 `_sandbox_workspace` 仅由授权会话读取。保存正式文件后可继续原会话。超时、取消及未知执行状态会回收容器，下一步恢复已保存的工作副本。见 [263 OpenSandbox 文件版本与执行恢复](../docs/263_OpenSandbox文件版本与执行恢复_2026-12-03.md)。
