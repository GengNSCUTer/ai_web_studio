# AI Web Studio · 智能知识工作台

在同一个工作区里用自己的资料问答、核对引用、生成文件，并决定哪些内容可以写回项目。适合个人和小团队自行部署。前端用 Next.js，后端用 FastAPI，数据依赖 PostgreSQL、pgvector 和 Redis。

[文档导航](docs/README.md) · [系统架构](docs/architecture.md) · [部署与升级](deploy/README.md) · [开发与评测](docs/evaluation.md)

## 先跑通一次资料问答

1. **启动服务。** 新环境按[部署手册](deploy/README.md)准备依赖、配置和数据库。已有数据的实例先读[升级流程](deploy/README.md#升级)。在已配置且尚未启动的仓库根目录运行 `bash deploy/run_services.sh`。已由 Supervisor 托管时，用 `bash deploy/run_services.sh ctl status` 查看现有进程。
2. **设置模型。** 打开默认地址 `http://127.0.0.1:32008`，登录后进入 `/settings`。先选问答模型并试发一条消息，再配置知识库使用的向量模型。问答服务支持 OpenAI 兼容接口、vLLM、Ollama 和 Anthropic。各服务可用的模型和能力取决于配置。
3. **验证资料。** 在 `/knowledge` 新建知识库，导入一份含有明确数字和出处的文档。依次点击「解析」「预览 Markdown」「生成索引」。等索引任务完成，在 `/chat` 选中该库，询问这个数字并要求给出出处。打开引用，核对数值、单位和原文。找不到证据时按[检索排查步骤](docs/knowledge.md)检查。
4. **交付文件。** 在允许使用相应工具的会话里要求生成报告。下载后核对正文和来源。需要保存到工作区时，再检查目标文件、版本和授权。可在 `/tasks?view=artifacts` 查看任务产物。

## 使用前要知道的事

- 关闭页面后，生成任务可以继续运行。要结束任务，请使用停止操作。中断恢复的范围见[聊天与上下文](docs/chat.md)。
- 聊天记录、会话摘要与跨会话记忆分别管理。处理敏感资料前，先了解[拒绝保存和关闭记忆的范围](docs/memory.md)。
- 分享链接有效期间，访问者可以看到会话的当前消息，包括分享后新增的内容。继续讨论私密内容前先撤销分享，或另开会话。
- 本地部署仍可调用外部模型和工具。连接外部服务前请核对可发送的内容。代码执行另需[隔离沙箱](deploy/SANDBOX.md)，工具授权和文件写入规则见[工具与文件](docs/tools.md)。

## 参与开发

从[前端开发](frontend/README.md)或[后端开发](backend/README.md)开始。接口定义可在本机默认地址 `http://127.0.0.1:32007/docs` 查看。提交前按[项目协作规范](AGENTS.md)检查受影响的功能和文档。
