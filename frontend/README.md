# 前端开发

使用 Node.js 22.18+。从仓库根目录进入 `frontend`，后续命令都在该目录运行。联调前启动[后端 API 和 Agent Worker](../backend/README.md)。

```bash
cd frontend
test -e .env.local || cp .env.local.example .env.local
npm ci
npm run dev -- --hostname 127.0.0.1 --port 32008
```

打开 `http://127.0.0.1:32008`。若 Supervisor 已占用此端口，先停托管的 `frontend` 或改用其他开发端口并同步后端 CORS 来源。

[环境示例](.env.local.example)中的 `BACKEND_BASE_URL` 是 Next.js 服务端可访问的 API 地址，默认 `http://127.0.0.1:32007`，不要追加 `/api`。`AUTH_COOKIE_SECURE` 在开发模式默认关闭，生产模式默认开启。仅本机 HTTP 调试可显式设为 `false`。更改 `.env.local` 后重启前端。

## 验证统一入口和历史记录

登录后访问 `/` 或 `/?view=studio`，应进入 `/chat`。在 `/tasks` 检查运行记录与待办，再验证原有的 `?run=` 和 `?view=artifacts` 链接。使用第二个普通账号登录，确认看不到绑定账号的旧线程和个人计划。

在任务中心打开「旧计划与授权」和「收件箱」，检查历史报告、审批预览和执行回执。旧记录仅供查阅，仍可撤销授权或撤回已批准的说明。已移交的计划可从详情进入「定时计划」。在对话侧栏打开「旧助手对话」，选择一条可续聊的记录，确认导入的消息带有来源标注。新计划在对话中保存，在任务中心确认和管理。

## 按症状排查

- **首页能打开，请求失败**。比较 `curl -i http://127.0.0.1:32008/api/health/ready` 和 `curl -i http://127.0.0.1:32007/health/ready`。只有前者失败时检查 Next.js 到后端的地址和网络。
- **页面提示「暂时无法验证登录状态」**。网络异常、服务端错误或响应不可解析时，[登录状态检查](src/components/studio-session.tsx)会保留现有 Cookie。先检查后端健康状态和 `BACKEND_BASE_URL`，恢复后点「重新加载」。没有 Cookie 时直接显示登录表单，只有 `/api/auth/me` 返回 401 才提示登录失效。
- **登录后仍返回 401**。检查浏览器是否保存并发送 HttpOnly Cookie。`src/app/api/backend/[...path]/route.ts` 把 `/api/backend/*` 转发至 `/api/*`，从 Cookie 生成 Bearer 请求头。排查时不要复制令牌到日志。
- **聊天没有更新**。在浏览器 Network 查看 `POST /api/backend/chat/runs` 返回的运行 ID，再查 `GET /api/backend/chat/runs/{id}/events` 是否持续收到事件。页面逻辑在 `src/components/chat-thread.tsx`，订阅在 `src/lib/chat-run-events.ts`。断线与取消见[聊天说明](../docs/chat.md)。

## 检查与生产构建

```bash
npm run lint
node --test tests/*.test.mjs
npm run build
```

本地验证生产构建时先释放端口，再运行 `npm run start -- --hostname 127.0.0.1 --port 32008`。整套服务见[部署手册](../deploy/README.md)。页面路由在 `src/app/`，业务规则见[文档导航](../docs/README.md)和[工具与审批](../docs/tools.md)。
