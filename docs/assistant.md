# 个人助手

所有账号登录后从 `/chat` 开始，在 `/tasks` 跟踪运行。旧个人助手的计划、收件箱、预授权和历史仅向部署者绑定的账号开放。原计划仍由个人 Worker 和 OpenClaw 执行。

## 继续旧对话

在聊天侧栏选择旧线程，检查工作区、遗漏的轮次和仍在进行的操作。运行结束后再续聊。[首次续聊](../backend/app/services/personal_threads.py)只将有完整回答的成功问答脱敏后按原顺序带入普通会话，不继承工具调用、文件权限和预授权。导入不会请求模型，也不会自动提取长期记忆。后续提问会按普通聊天的上下文规则使用导入内容。

重复续聊打开同一个会话，原线程保留供查阅。删除新会话后不会通过旧链接重新导入。切换到[旧入口](../frontend/README.md#验证统一入口与回退)不会撤销已经建立的映射。

## 第一次交付报告

1. 在任务中心的「计划与授权」新建任务。选择工作区，勾选输入文件。需要写回报告时，请使用可以核实全文的 UTF-8 原件。只需调研时可以填写公开网页地址，不选目标报告。需要写回但没有报告文件时，先上传一个带标题的 UTF-8 Markdown 文件，在「目标报告文件」确认选中的文件。首次试用请用可恢复的副本。
2. 在目标中写清楚希望跟踪的变化、需要核对的来源、输出格式和无变化时的处理。比如「对照昨天的记录，只把新增或更正的发布信息写入日报，保留历史条目和来源链接。没有变化时保留原文。」
3. 选择「周一至周五」和北京时间 `09:00`，保存后点「立即运行」。日历按星期计算，不区分法定节假日与调休。也可选手动、单次或每天。
4. 打开「收件箱」，核对本次写入的完整内容，再决定是否批准。在任务详情查看运行结果，从「来源与交付」下载项目当前文件。每次成功写入后，服务会走下载路径回读校验。未读齐指定来源、报告版本变化或回读失败时，不能凭模型回复认定已交付。
5. 连续自动执行前在任务详情添加预授权，明确截止时间和最多次数。授权可撤销。已在等待的单次审批仍需单独处理。先在 Web 核对结果，再按需启用本人飞书通知。

## 授权与数据范围

| 操作 | 执行边界 |
| --- | --- |
| 资料 | 只读本次选择的项目文件与报告，遵守工作区工具开关。网页限任务中列出的公开 URL，需先在工作台配置网页读取工具和凭据。运行详情区分全文、节选和覆盖未知，从最近十次成功运行中查找同一来源，只有两次都取得全文才判断全文是否变化。 |
| 知识与记忆 | 限本人当前项目的知识库、允许使用的个人和当前项目记忆。记忆关闭后停止查询。技能建议先进入收件箱，批准后作为同范围任务的操作说明，可撤回。技能说明不授予执行权限。 |
| 更新报告 | 每个任务仅能更新一个已选的 `.md` 文件，按文件 ID 授权。审批后执行前复核所有输入原件及修订。缺少完整来源时保留已有调研摘要，阻止正式写回。相同正文和相同下载字节沿用原版本。完整报告上限 64,000 字符。 |
| 运行脚本 | 仅走 [OpenSandbox](../deploy/SANDBOX.md)。授权标识为 `skill_key@release_id:script_path`，执行时核验已安装版本与输入文件。临时代码每次都要审批。批准前核对作业 ID、代码或发行版、文件修订、镜像和配额。预览 10 分钟有效，过期或输入变化后需核对新预览。拒绝后原作业不会入队。禁止宿主命令兜底。 |
| 飞书 | 仅本人私聊，支持查看任务、暂停、提出草稿。助手代建的任务须在 Web 核对范围并确认后才调度。主动通知限绑定的本人，按任务单独审批或授权。群聊和飞书内审批关闭。 |

[来源核验](../backend/app/services/personal_tools.py)要求文件解析文本不超过 64,000 字符、未经脱敏，且与可下载原件的 UTF-8 字节一致。PDF、Office 的解析文本通常无法满足原件核验。网页需要上游明确确认全文，正文不超过 24,000 字符且未截断或脱敏。当前 Exa 返回节选，把这类 URL 列入报告必读来源会阻止写回。可以先核对全文并上传为文本，改选该文件作为来源。

模型只能暂停正在执行的任务。本人仍可在 Web 或已绑定的飞书私聊控制其他任务。

助手会向所配置的模型发送任务、适用的历史、所选资料和工具结果。模型请求可能计费，网页读取与知识检索可另行调用已配置的服务。PostgreSQL 保存任务、工具参数与结果、审批和投递记录。Gateway 的会话和运行时配置存放在私有运行目录。保护两处数据和备份，切换使用者前停用旧入口，隔离旧的私聊及会话状态。

## 部署

按[部署手册](../deploy/README.md#升级)停写、备份、更新 Python 依赖、迁移和构建前端。数据库至少要升级到本版本的迁移头。默认不启动助手角色，未指定本人时助手 API 对普通登录返回 404。以下命令在仓库根目录运行，沿用原 Supervisor 的 `AIWS_RUN_DIR` 和 `AIWS_PYTHON`。

### 安装独立 Gateway

[安装脚本](../integrations/openclaw/run.sh)适用于 Linux x86-64，需要 npm 和可用的软件源。它将 Node、OpenClaw 和飞书插件安装在运行目录下，版本由脚本固定。安装前先检查运行目录可用空间。

```bash
bash integrations/openclaw/run.sh install
gateway_env="${AIWS_RUN_DIR:-$PWD/.runtime}/personal-gateway.env"
(umask 077 && set -C && : > "$gateway_env")
```

已有配置文件请保留。文件必须由当前用户拥有，权限为 `0600`，且不能是符号链接。通过受信的编辑器或密钥管理服务填写以下变量。两份文件中的同名值应一致。令牌分别用独立随机值，避免在命令行、日志和 Git 中留下凭据。

| 变量 | 放置位置 | 填写内容 |
| --- | --- | --- |
| `AIWS_PERSONAL_USER_ID` | `backend/.env` | 本人账号的 `users.id`，可在本人登录的 `/api/auth/me` 响应中核对。不要填邮箱或用户名。 |
| `AIWS_OPENCLAW_URL` | 两份文件 | 例如 `ws://127.0.0.1:18789`，仅回环地址。 |
| `AIWS_OPENCLAW_TOKEN` | 两份文件 | Worker 调用 Gateway 的令牌。 |
| `AIWS_STUDIO_BRIDGE_TOKEN` | 两份文件 | Gateway 调用工具的独立令牌。 |
| `AIWS_STUDIO_BRIDGE_URL` | `personal-gateway.env` | 默认部署填 `http://127.0.0.1:32007`，不加路径。 |
| `AIWS_OPENCLAW_TMPDIR` | `personal-gateway.env`，可选 | 默认使用 Gateway 状态目录下的 `tmp`。若上传恢复或 SQLite 快照清理报目录可被组写入，指定长期存在的专用临时目录。要求绝对路径、无符号链接、当前用户所有、权限 `0700`，上级目录也须安全。 |
| `AIWS_OPENCLAW_USE_OWNER_PROVIDER` | `personal-gateway.env` | 填 `true` 时，[启动器](../integrations/openclaw/launch.py)从数据库只读加载本人现有的 `openai-compatible` 模型配置，解密后仅将模型所需参数和网关配置交给 Node。切换模型或更新凭据后重启 Gateway。 |
| `AIWS_OPENCLAW_BASE_URL`、`AIWS_OPENCLAW_MODEL`、`AIWS_OPENCLAW_API_KEY` | `personal-gateway.env` | 绑定本人模型时必须省略这三项。独立模式须提供支持工具调用的 OpenAI 兼容 Chat Completions 接口根地址（通常以 `/v1` 结尾）、供应商模型 ID 和密钥。远端使用 HTTPS，本机允许回环 HTTP。 |
| `AIWS_FEISHU_OPEN_ID` | 两份文件，可选 | 此应用下本人的 `ou_` 开头的 Open ID。 |
| `AIWS_FEISHU_APP_ID`、`AIWS_FEISHU_APP_SECRET` | `personal-gateway.env`，可选 | 与 Open ID 配套的飞书应用。启用机器人、私聊消息接收事件、长连接与所需的收发消息权限。未启用飞书时省略全部飞书变量。 |

[Gateway 配置](../integrations/openclaw/config.mjs)由启动器生成。不要手改生成文件，不要向外转发 Gateway 端口或 `/api/internal/`。浏览器通过工作台 API 操作，只有本机插件可以带独立令牌回调工具。Gateway 进程不需要数据库或沙箱管理凭据。

### 启动与验收

先验证配置，再按部署手册加载 Supervisor 配置并使后端使用新环境。已运行的服务先查状态，避免启动第二套。

```bash
bash integrations/openclaw/run.sh validate
bash deploy/run_services.sh ctl status
bash deploy/run_services.sh ctl start openclaw-gateway
bash deploy/run_services.sh ctl start personal-agent-worker
curl -fsS http://127.0.0.1:32007/health/runtime
```

完成业务核验后，如需随 Supervisor 启动，运行 `bash deploy/run_services.sh personal-autostart true`。该命令只写入运行目录的配置。选择合适的维护窗口执行 `bash deploy/run_services.sh ctl reread` 和 `bash deploy/run_services.sh ctl update openclaw-gateway personal-agent-worker`，再核对状态。关闭自启时改用 `false` 并重新加载。更新配置可能重启对应角色。

- 核对数据库版本与迁移头一致、`personal_worker` 为 `ready`。需要沙箱时另查 `sandbox_worker`。已配置仅代表参数存在，需发一条无副作用的消息确认实际模型可用，再按[第一次交付报告](#第一次交付报告)验证真实业务。
- [调度器](../backend/app/services/personal_worker.py)按任务避免重叠，停止数日后合并补跑最近一次错过的计划。等待本人或沙箱时保留进度。暂停会停止新的执行和工具操作，恢复后继续调度。取消会使待处理的审批、授权和本地执行失效。已提交的沙箱作业或已发出的网络请求可能继续完成。
- 如果网关在完成回答后重启，本轮重试可能遇到输入已提交的冲突。[网关客户端](../backend/app/services/personal_gateway.py)只从同一会话、同一轮次的历史恢复唯一完整回答。历史缺失或状态无法核实时，先检查运行回执、当前报告版本和沙箱作业，再决定是否重新执行。
- 任务结果和通知投递分别记录。通知连接失败可以重试，发送后缺少确认时标为状态未知，先核对飞书，避免重复发送。更换接收人后需重新核对授权。
- 排查时先查 `ctl status`、`ctl tail personal-agent-worker` 和 `ctl tail openclaw-gateway`。回调 403 时检查两个令牌的用途、回环来源和当前会话。写入失败时检查目标是否仍属该工作区、文件版本是否变化、工作区是否只读。停用时先暂停任务，停止两个可选角色，移除本人绑定并重启后端。旧工作台和历史仍保留。

### 隔离验收

使用独立空库、Redis、上传与索引目录、回环端口和独立运行目录。只用测试账号和可覆盖的样本，不复制生产凭据或真实资料。在仓库根目录运行 `python integrations/openclaw/smoke_model.py`，测试 Gateway 使用独立模型模式，根地址设为 `http://127.0.0.1:38974/v1`，模型名和密钥均填 `mock`，关闭飞书。然后启动隔离的 API、Gateway、Worker 和前端。

登录后创建工作区，上传一份输入文档和一份 Markdown 报告，创建不带 URL 和预授权的手动任务。运行后应先看到审批，拒绝后原文件保持不变。再次运行并批准后，通过下载确认正文为 `## 测试报告`，检查任务详情的读写回执。该[模拟服务](../integrations/openclaw/smoke_model.py)只验证调用协议、审批和交付路径。真实模型的规划效果、飞书与外部工具仍需单独验收。
