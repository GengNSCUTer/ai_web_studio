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

固定版本为 deepseek-ai/deepseek-harness 的 `c66d0951286d8351e85186dc50d660ae2703ba4c`。随改编代码保留 [MIT 许可](deepseek-harness/LICENSE)，Copyright (c) 2026 DeepSeek。

[工具注册表](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/tools/src/index.ts#L34-L72)的集合限制及[注册时复制集合](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/tools/src/index.ts#L267-L289)移植到 [file_scope.py](../backend/app/services/tools/file_scope.py)。本地用不可变集合取各层允许范围的交集，任一层拒绝即排除；将同一判定用于工作区文件 ID。原文引用解析和按用户、项目校验文件归属由本项目实现。未引入上游插件注册表、运行时或执行服务。
