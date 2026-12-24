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

## 验证统一入口与回退

登录后访问 `/` 或 `/?view=studio`，应进入 `/chat`。在 `/tasks` 检查运行记录与待办，再验证原有的 `?run=` 和 `?view=artifacts` 链接。使用第二个普通账号登录，确认看不到绑定账号的旧线程和个人计划。

如需临时恢复旧入口，在 Next.js 服务端设置 `AIWS_LEGACY_WORKSPACE=1` 并重启前端。移除该变量并重启即可恢复统一入口。切换只影响导航，已续聊生成的会话仍保留在 `/chat`。后端[停用旧执行](../deploy/README.md#移交旧计划与回退)时，即使设置此变量，绑定账号也会进入统一对话。检查任务中心中的旧运行、旧授权和收件箱，核对原有链接可查看，无法新建或执行旧任务。

## 按症状排查

- **首页能打开，请求失败**。比较 `curl -i http://127.0.0.1:32008/api/health/ready` 和 `curl -i http://127.0.0.1:32007/health/ready`。只有前者失败时检查 Next.js 到后端的地址和网络。
- **登录后仍返回 401**。检查浏览器是否保存并发送 HttpOnly Cookie。`src/app/api/backend/[...path]/route.ts` 把 `/api/backend/*` 转发至 `/api/*`，从 Cookie 生成 Bearer 请求头。排查时不要复制令牌到日志。
- **聊天没有更新**。在浏览器 Network 查看 `POST /api/backend/chat/runs` 返回的运行 ID，再查 `GET /api/backend/chat/runs/{id}/events` 是否持续收到事件。页面逻辑在 `src/components/chat-thread.tsx`，订阅在 `src/lib/chat-run-events.ts`。断线与取消见[聊天说明](../docs/chat.md)。

## 检查与生产构建

```bash
npm run lint
node --test tests/*.test.mjs
npm run build
```

本地验证生产构建时先释放端口，再运行 `npm run start -- --hostname 127.0.0.1 --port 32008`。整套服务见[部署手册](../deploy/README.md)。页面路由在 `src/app/`，业务规则见[文档导航](../docs/README.md)和[工具与审批](../docs/tools.md)。
