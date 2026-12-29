# AI Web Studio 文档导航

初次使用从[一次资料问答](../README.md#先跑通一次资料问答)开始。排查问题时，先确定是请求没被接收、任务还没完成，还是结果与预期不符。

## 按问题查找

| 想弄清楚的问题 | 去哪里看 |
| --- | --- |
| 如何保存周报计划、审批写回、管理授权和继续旧对话？ | [工作区计划与旧助手迁移](assistant.md) |
| 页面、API、Worker 和数据库怎样协作？哪个进程负责恢复？ | [系统架构](architecture.md) |
| 断线后能否续看？历史、附件和引用为什么没有全部进入回答？ | [聊天与上下文](chat.md) |
| 为什么这条事实没记住，上一轮的偏好却还在？怎样拒绝保存？ | [长期记忆](memory.md) |
| 文档导入后为什么搜不到？引用指向的原文如何核验？ | [知识库与检索](knowledge.md) |
| 工具为什么没有执行？审批、下载、写回和沙箱副本有什么区别？ | [工具、权限与文件](tools.md) |
| 如何做回归验证？历史成绩能证明什么，还有哪些缺口？ | [测试与评测](evaluation.md) |

## 按工作查找

- 设置[持续跟进](assistant.md#持续跟进一项决定)，在任务中心核对建议和原文，或从多次纠正中提炼[个人方法](assistant.md#从纠正中提炼个人方法)。效果与局限见[跟进评测与回放](evaluation.md#个人跟进离线回放)。
- 了解运行架构、DeepSeek Harness 对照和权限边界，查阅[统一执行的设计取舍](architecture.md#统一执行的设计取舍)。
- 开发页面、代理转发或 API，分别看[前端入口](../frontend/README.md)和[后端入口](../backend/README.md)。
- 安装、升级、备份、恢复或检查进程，按[部署手册](../deploy/README.md)操作。需要执行代码时另查[沙箱手册](../deploy/SANDBOX.md)。
- 修改项目说明前先看[文档维护规则](../AGENTS.md#2-文档维护)。

## 追溯旧记录

[云端 AI 工作空间与 Agent Harness 改造方案](https://github.com/GengNSCUTer/ai_web_studio/blob/aaa926c6b19f3e57ce5b546d5bd5f21f9231c888/plan/architecture-ai-workspace-1.md)保留了合并前的架构对照、分阶段任务和验收范围。当前操作流程见[工作区计划与旧助手迁移](assistant.md)。

旧编号报告和阶段计划可从整理前的 Git 提交 `b1cc8a4` 查阅。以下命令在仓库根目录只读执行，不会改动当前文件。

```bash
git -c core.quotePath=false ls-tree -r --name-only b1cc8a4 -- docs plan
git show 'b1cc8a4:docs/265_长期记忆按需读取与拒绝保存_2026-12-15.md'
```

要追踪整理后的某个主题，例如记忆策略的变化，用 `git log -p -- docs/memory.md`。历史报告里的环境、测试成绩和上线状态只适用于对应批次。
