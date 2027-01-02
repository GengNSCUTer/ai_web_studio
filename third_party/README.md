# 持续跟进所用的上游材料

本目录保留随相应代码或改编材料分发的原始许可和声明。这些声明只涉及下列材料。仓库根目录未提供项目整体许可证。

## Hermes Agent

固定版本为 NousResearch/hermes-agent 的 `1b8559415cba86e7af63a2428cb7c6728dc85760`。两份技能的文件头都声明 MIT。随[本地跟进方法](../backend/app/skill_manifests/followup/SKILL.md)保留[完整许可与凭据声明](hermes-agent/LICENSE)，Copyright (c) 2025 Nous Research。

| 上游文件 | 版本与署名 | 本地改编 |
|---|---|---|
| [skills/research/competitor-news-monitor/SKILL.md](https://github.com/NousResearch/hermes-agent/blob/1b8559415cba86e7af63a2428cb7c6728dc85760/skills/research/competitor-news-monitor/SKILL.md#L56-L83) | 0.1.0 · Ben Barclay (benbarclay), Hermes Agent | 按上次完整检查比较变化，合并同源报道，对照用户条件判断影响 |
| [skills/research/grounded-citations/SKILL.md](https://github.com/NousResearch/hermes-agent/blob/1b8559415cba86e7af63a2428cb7c6728dc85760/skills/research/grounded-citations/SKILL.md#L221-L248) | 1.3.0 · Hermes Agent + Teknium | 区分摘要、截断和正文，保留证据限制及分歧，引用本轮标签和短引文 |

两份方法合为中文说明，元数据改用字符串映射，版本在本地独立维护。未引入上游的命令、宿主目录、调度、发布、凭据或工具权限。原始技能不安装到账号。

## Nod

固定版本为 n8n-io/nod 的 `bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5`。下列评测文件的提交作者为 Albert Alises。随相关材料保留 [Apache-2.0](nod/LICENSE) 及 [NOTICE](nod/NOTICE)，Copyright 2026 n8n GmbH。

- [evals/src/proactivity.ts](https://github.com/n8n-io/nod/blob/bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5/evals/src/proactivity.ts) 原样放在 [nod/evals/src/proactivity.ts](nod/evals/src/proactivity.ts)。[离线汇总脚本](../scripts/summarize_followup.mjs)用 Node 24 直接导入 `summarizePopulation`，类型导入运行时会被移除。脚本独立转换逐例计数，保留备稿准确率，单列提醒准确率并把缺测的必要提醒计入召回分母。
- [evals/src/world/proactivity-stress.ts](https://github.com/n8n-io/nod/blob/bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5/evals/src/world/proactivity-stress.ts) 的目标变更、重复来源、处理竞态、暂缓与来源中断情形用于设计[本地虚构轨迹](../backend/evals/personal_followup_v1.json)。本地重写资料、时序和判定条件，未移植场景框架或运行服务。

这里未引入 NOTICE 中另列的语音处理器、插件模式或图标。Python 服务无需 Node。更新上游时逐项复核版本、许可和适配测试，运行期间不拉取上游文件。

## DeepSeek Harness

改编自 deepseek-ai/deepseek-harness，以下各项链接固定对应提交。随改编代码保留 [MIT 许可](deepseek-harness/LICENSE)，Copyright (c) 2026 DeepSeek。

[步骤复核](../backend/app/services/tools/task_progress.py)参考[记录同参重复及拒绝](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/guard/repeat-tool-reminder/src/index.ts#L191-L243)和[从记录恢复未决事项](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/docs/subsystems/todo.md)，本地按工作流回执统计失败并区分观察批次。[工具前置检查](../backend/app/services/tools/preconditions.py)参考[授权后执行守卫](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/core/tools/src/pipeline.ts#L328-L341)及[守卫的拒绝接口](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/core/tools/src/index.ts#L589-L597)，只可追加拒绝。两处均独立实现，未复制上游源码。

[依赖校验](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/team/agent-team/src/task-graph.ts)与[归属及重新打开任务](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/team/agent-team/tests/team.spec.ts#L706-L748)用于[本地任务板](../backend/app/services/agent_team/board.py)，本地另按上游尝试变化递推失效。[跨 Worker 场景](../backend/tests/test_team_recovery.py)参照[团队重启](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/team/agent-team/tests/persistence.spec.ts#L139-L180)和[工具执行中断](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/session/session-checkpoint-policy/tests/crash-recovery.e2e.ts)，以本地数据库和脚本化模型核对实际读取次数与最终任务状态。

[重复调用提示](../backend/app/services/agent_graph/tool_progress.py)改编自[调用完成后提示、保留原决定](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/guard/repeat-tool-reminder/src/index.ts#L203-L243)。本地比较已有执行指纹，不回显参数。[进展测试](../backend/tests/test_auto_progress_policy.py)也参考 [OpenClaw 的循环纠偏场景](https://github.com/openclaw/openclaw/blob/cdecc55fc77807b9dfc402176b17ceba257b3e2c/qa/scenarios/runtime/tool-loop-global-breaker.yaml)，自编文件与模型响应，沿用本地预算，未复制其代码或样例。

[创建无主任务](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/team/agent-team/src/task-board.ts#L56-L90)和[按版本认领、释放、完成及所有者校验](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/team/agent-team/src/task-board.ts#L118-L205)移植到 [work.py](../backend/app/services/agent_team/work.py)。本地用父运行数据库事务及加密回执替代日志事务，绑定成员的当前尝试。查证目标只取真实搜索命中或已读区间，依赖仅能指向已有查证，完成还须覆盖同版本原文。[依赖、争领、旧版本和释放测试](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/team/agent-team/tests/team.spec.ts#L555-L608)改编为 [Python 规则和 Worker 测试](../backend/tests/test_team_work.py)。

[成员恢复](../backend/app/services/agent_team/session.py)改编自 [Session 中断修复](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/session/src/repair.ts)对未开始、结果未知和已有结果的分流。结合 [Subagent 独立会话](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/subagent/subagent/README.md)设计，每次尝试单独保存只读图，接管时经父任务租约与权限复查后继续，未知结果不会自动补发。见[成员交接测试](../backend/tests/test_team_session.py)。

[补试投影、可取消等待及发送前登记](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/llm/llm-retry/src/index.ts#L121-L179)、[请求结束时的取消检查](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/agent-loop/src/agent.ts#L487-L509)和[区分未开始与结果未知](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/session/src/repair.ts#L14-L39)改编到 [planning_recovery.py](../backend/app/services/planning_recovery.py) 与 [agent_planning.py](../backend/app/services/tools/agent_planning.py)。本地用运行行锁和 LangGraph 检查点核对未发补试，沿用原预扣额度和剩余等待时间。不生成虚拟工具结果。见[跨 Worker 测试](../backend/tests/test_planning_recovery.py)。

[任务生命周期](../backend/app/services/agent_plugins.py)参照[上游阶段说明](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/docs/agent-lifecycle.zh.md)覆盖聊天、成员与固定步骤后台任务，按上述 MIT 许可移植 [pre-step](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/agent-loop/src/agent.ts#L291-L316)、[request-finish](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/agent-loop/src/agent.ts#L496-L509) 的顺序分发、[宿主选择校验](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/agent-loop/src/agent.ts#L631-L646)及[作用域清理](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/agent-loop/src/index.ts)。Python 适配只传不可变脱敏事实，逐项校验限制策略。依据[上游请求收尾用例](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/agent-loop/tests/request-finish.spec.ts)在[本地测试](../backend/tests/test_agent_plugins.py)验证监听失败、取消优先及补试边界。

[工具注册表](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/tools/src/index.ts#L34-L72)的集合限制及[注册时复制集合](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/tools/src/index.ts#L267-L289)移植到 [file_scope.py](../backend/app/services/tools/file_scope.py)。本地用不可变集合取各层允许范围的交集，任一层拒绝即排除；将同一判定用于工作区文件 ID。原文引用解析和按用户、项目校验文件归属由本项目实现。未引入上游插件注册表、运行时或执行服务。

## Agent 评测中的公开题源

| 来源 | 固定版本与许可 | 本项目用途 |
| --- | --- | --- |
| [BFCL v4](https://github.com/ShishirPatil/gorilla/tree/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard/bfcl_eval/data) | ShishirPatil/gorilla，Apache-2.0 | 选取单轮题，核对首步规划，不运行题中函数 |
| [LongMemEval-cleaned](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/tree/98d7416c24c778c2fee6e6f3006e7a073259d48f) | xiaowu0162，MIT | 复核用户记忆检索和证据注入 |
| [Toolathlon](https://github.com/hkust-nlp/Toolathlon/tree/702e7ff5a0c49c341097642e42218431fca19018) | hkust-nlp，仓库 MIT | 文件、检索与业务交付任务 |
| [MCP-Atlas](https://huggingface.co/datasets/ScaleAI/MCP-Atlas/tree/8c563b55d7c967755f474299848049834d624617) | ScaleAI，数据 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | 中文标题为本地概述，原题及评分材料按编号定位 |
| [τ²-bench](https://github.com/sierra-research/tau2-bench/tree/9826b62bc1ef4d00e70339c0d84a083d7e35ec79) | sierra-research，仓库 MIT | 仅使用上游模拟环境中的用户对话与业务任务 |

[公开题清单](../backend/evals/public/)记录上游来源、任务编号和中文概述。仓库许可不代表第三方附件可重新分发。
