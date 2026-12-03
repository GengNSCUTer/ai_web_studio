# Sandbox 任务会话与 Skill 运行环境

2026-12-03

在 `/plugins` 预览 Python 时可以勾选任务级授权。首次确认时固定当前用户、项目、ChatRun、镜像摘要、配额、原件版本及启用的 Skill 发行。后续命令和临时文件编辑沿用该会话的授权。工作副本位于 `/work/workspace`，只读原件仍在 `/work/in`，最终下载产物写入 `/work/out`。

`SandboxSession` 保存授权与容器绑定，`SandboxJob` 继续使用原有租约和命令 ID。Worker 用 PostgreSQL 配额锁同事务领取，可执行不同会话的任务，同一会话的命令和工作副本写入串行。容器空闲回收后可从最近一个完整提交的文件快照恢复，授权到期或撤销时清理副本。未知是否派发的命令收口为失败。Python Kernel 只在容器中保留内存状态，重启或容器销毁后重新创建。

在插件中心预览工作副本差异后，可以单独确认正式提交。提交在一个数据库事务中校验工作副本版本、原文件摘要及 `FileRevision`，写入新版本文件、创建新交付文件或删除项目记录。文本原件可以编辑，已有二进制原件的替换仍需通过新的文件交付。新的正式文件支持与 `/work/out` 一致的根目录交付格式。嵌套路径用于沙箱内部工作。

工作副本工具支持目录、分页文本读取、写入、唯一文本替换、删除和提交预览。运行工具提供命令、Python Kernel、状态查询及取消。LangGraph 原生 Task 返回工具回执，临时写入和任务创建接入已有的业务收据。调用新工具时仍执行工作区规则和当前任务权限核对。

插件中心可以上传 2 MiB 内的标准 Skill 包。支持 `metadata`、`license`、`compatibility`、运行环境和依赖声明，也支持公开 GitHub 仓库目录导入。GitHub 导入固定 40 位 Commit SHA 并按 Blob 拉取。脚本经静态检查后进入现有独立审核流程，依赖由固定镜像供应。运行环境分为 Office、Data、Coding、Browser 四个 Docker 构建目标。已审核的 Coding Skill 可以声明一个 Python stdio MCP Server 和有限工具清单，调用前仍需用户确认。

Browser 使用隔离 Chromium 执行导航、填表、截图和受限下载。域名由 Worker 配置，通过固定公网 DNS 绑定中继 HTTPS，不开放容器直接出网。配置凭据时按精确域名注入用户账户的 Bearer，表单 POST 需要本次单独确认，并核对地址和字段。只读网页目前支持无 JavaScript 的静态页面与表单，恢复接管期间停止重放 POST。

## 验证

独立 PostgreSQL 从空库迁移到 `20261203_01`，Playwright 验证工作台两步执行、差异预览与正式提交。真实 OpenSandbox 验证容器复用、Python Kernel 保留变量、Data 计算、Coding stdio MCP，以及 Chromium 经测试中继填表与截图。GitHub 公共 Skill 实测导入并核验提交身份。Browser 公网连接受目标网络可用性影响，正式域名及凭据须随部署配置验收。

迁移和运行设置见 [OpenSandbox 运行手册](../deploy/SANDBOX.md)。
