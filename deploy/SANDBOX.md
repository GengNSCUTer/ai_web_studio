# OpenSandbox 运行手册

沙箱为可选角色。Web 负责授权与文件交付，`sandbox-worker` 使用 OpenSandbox 1.3.0 Python SDK。只有 Worker 持有管理凭据，只有隔离节点的 OpenSandbox 服务访问该节点的 Docker socket。审批和写回规则见[工具与文件](../docs/tools.md)。

## 隔离与镜像

- 使用独立 KVM 或专用执行节点，核验 cgroup v2、gVisor `runsc` 和容器可写层配额。`overlay2` 使用启用 `pquota` 的 XFS。配额未生效时暂停接单。
- 参照 [服务配置](opensandbox.toml.example) 固定 Server、execd 和业务镜像 digest。宿主挂载白名单指向专用空目录，空列表可能放开挂载。用 [Dockerfile](../backend/sandbox/Dockerfile) 构建默认 `office` 档位，按需发布 `data`、`coding`、`browser`。依赖变更走镜像审核。
- 控制面和数据面仅允许受信 Worker 访问。单端口代理模式设 `AIWS_OPENSANDBOX_SERVER_PROXY=1`，VM 内执行端口绑定回环。直连时核对私网 `publish_host` 和两端端口范围，示例为 40000–40199。
- 对照 [VM 防火墙示例](opensandbox-vm.nft) 检查实际网桥，关闭容器间通信，阻断容器主动访问宿主、内网、管理面、元数据服务及外网。Browser 通过 Worker 中继访问精确批准的 HTTPS 域名，凭据仅按授权映射。

## 配置与启用

从仓库根目录以 Worker 账号执行。沿用 Supervisor 的 `AIWS_RUN_DIR`，自定义环境文件时使用绝对路径。

```bash
worker_env="${AIWS_OPENSANDBOX_WORKER_ENV:-${AIWS_RUN_DIR:-$PWD/.runtime}/opensandbox-worker.env}"
(umask 077 && mkdir -p "$(dirname "$worker_env")" && set -C && cat deploy/sandbox-worker.env.example > "$worker_env")
```

已有文件直接检查，勿覆盖。[启动脚本](run_sandbox_worker.sh) 会 `source` 此文件，要求当前账号所有的普通文件、非符号链接、权限 `0600`。仅使用可信内容。按[示例](sandbox-worker.env.example) 填写 `AIWS_OPENSANDBOX_URL`、`AIWS_OPENSANDBOX_API_KEY`、`AIWS_OPENSANDBOX_IMAGE`，核对资源、会话和并发限制。不要将管理密钥写入通用环境或日志。

在 **Supervisor 启动环境** 设置 `AIWS_MANAGE_SANDBOX=true`。Worker 专用文件在角色启动后才读取。首次启动可用 `AIWS_MANAGE_SANDBOX=true bash deploy/run_services.sh`。已有实例通过原托管单元更新环境并重启，避免启动第二套。仅修改 Worker 文件时使用 `bash deploy/run_services.sh ctl restart sandbox-worker`。

## 验收与故障恢复

1. 用 `bash deploy/run_services.sh ctl status sandbox-worker` 和 `bash deploy/run_services.sh ctl tail -f sandbox-worker` 检查就绪。`/health/workers` 不覆盖沙箱。验证 `runsc`、`no-new-privileges`、UID 10001、CPU、内存、进程数、磁盘、超时及出网限制。
2. 在 `/plugins` 验证预览、首次审批、同会话多步执行、二进制下载、确认写回和版本恢复。检查 `GET /api/plugins/sandbox/metrics?project_id=...`。市场审核员通过后端 `AIWS_PLUGIN_REVIEWERS` 指定逗号分隔的用户 ID，重启 `backend` 生效，作者不得自审。
3. 在隔离环境演练取消、超时及 Worker 接管。通过容器 ID、命令 ID 和游标恢复收集。派发状态不明时检查失败记录与容器回收，重新授权后再执行，避免重复副作用。容器回收后从最近成功的工作副本恢复。

## 升级与回退

暂停新任务并排空旧命令，执行 `bash deploy/run_services.sh ctl stop sandbox-worker`，再按[统一升级流程](README.md#升级)停写和备份。`data_backup.py` 不会自动暂停此角色。保留完整 `UPLOAD_DIR`，包括 `_sandbox_staging` 和 `_sandbox_workspace`。工作副本正文与 PostgreSQL 中的授权、版本元数据必须来自同一恢复点。回退见[恢复演练与回退](README.md#恢复演练与回退)。
