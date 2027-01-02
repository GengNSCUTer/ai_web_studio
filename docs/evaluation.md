# Agent 400 题与专项验证

只想查看任务时，从仓库根运行 `python3 scripts/public_benchmarks.py --list`。这个[统一入口](../scripts/public_benchmarks.py)只读清单和显式提供的报告，不启动业务任务、下载或模型请求。六组共 **400 道唯一题**。原 300 题保留题号、拆分和判分，新加 100 题。开发 318 题、测试 82 题按用途划分，不能作为盲测。多轮任务按整场计，重复运行、不同策略和跟进时点均不增加题量。

| 组名 | 开发 | 测试 | 任务 | 主要判断 |
| --- | ---: | ---: | --- | --- |
| [workspace](#工作区任务) | 80 | 20 | 单文件自主查找、工作区分析、文档交付、知识取证、文件审批各 20 题 | 业务检查项与实际交付 |
| [workflows](#外部工作流) | 104 | 26 | Toolathlon 30、MCP-Atlas 30、τ² 70 | 各上游独立运行和评分 |
| [bfcl](#首步工具规划) | 64 | 16 | BFCL v4 五类各 16 题 | 首步工具与参数，或不调用 |
| [memory](#记忆检索) | 48 | 12 | LongMemEval 跨会话和时间推理各 20 题，知识更新和单会话用户信息各 10 题 | 目标证据是否全部进入上下文 |
| [auto](#自动规划和恢复) | 18 | 6 | 文件比较、知识与文件联合取证、故障换路 | 工具、证据、回答、引文和交付 |
| [personal](#个人跟进离线回放) | 4 | 2 | 六条跨时点委托 | 各时点的决策、引用及重复提醒 |

**按组报告成绩。** 未提供报告的组没有成绩。材料可读、脚本回放通过、模型首步选对工具、最终交付合格分别回答不同问题，不合并成总通过率。BFCL 和记忆新报告用 `sample_version=2`，复核时分别列出原题与新增题。旧报告缺少此字段时只接受完整原题，缺题不能按扩容后的分母报成绩。

## 查看和复核

统一清单只需 Python 3.11 和标准库。`--agent` 与默认入口相同。`--group`、`--split`、`--cohort original`（原题）或 `--cohort added`（新增）与可重复的 `--id` 共同筛选清单。`--export` 新建 JSON 或 CSV，不覆盖原文件。导出内容含中文目标、来源、原题号、执行和核验入口，不能用作给模型的完整输入。

```bash
mkdir -p .runtime
OUT=$(mktemp -d .runtime/eval.XXXXXXXX)
python3 scripts/public_benchmarks.py
python3 scripts/public_benchmarks.py --group auto --split test --list
python3 scripts/public_benchmarks.py --id S01 --id tau2-retail-0 --list
python3 scripts/public_benchmarks.py --export "$OUT/tasks.csv"
python3 scripts/public_benchmarks.py --split test --export "$OUT/test.json"
```

`--result 组名=文件` 可重复使用。提供该组或子套题生成的完整原生报告，[报告核验](../scripts/public_results.py)按该报告原分母复算，清单筛选不改变分数。子集冒烟、仅校验的输出、人工汇总和外部工作流的上游报告都不能作为本地全组实测。

### 运行环境和费用

下文从仓库根使用已安装[后端依赖](../backend/README.md)的 Python 3.11。先准备新输出目录 `$OUT`。本地回放使用以下环境，涉及分词的脚本还需缓存 `cl100k_base`。读取 Atlas 数据需要另装 PyArrow。

```bash
export APP_ENV=test PYTHON_DOTENV_DISABLED=1 PYTHONPATH=backend:.
PY=backend/.venv/bin/python
```

- 先核对模型、凭据来源、授权范围、请求与费用上限。真实工作区执行、联网工具、向量接口、用户模拟和裁判都可能产生费用或写入。只使用隔离账号和数据，禁止连接真实邮箱、商店和订单系统。下载上游材料不等于允许执行其中的命令。
- 付费参数 `--deepseek-fd`、`--siliconflow-fd` 接收由授权父进程传入的匿名管道读端编号。需要 `DEEPSEEK_API_KEY` 的专项仅通过受控进程注入。不要在参数、命令历史或报告中写入密钥。预期结果、私有用户目标、参考轨迹与评分依据均不得发送给被测助手。
- 记录代码与题本版本、模型、预算、时间、实际执行数、失败和跳过原因、工具副作用及清理结果。脱敏报告留在私有输出目录。一次复核不能证明重复稳定性。多轮重测要分开保存原始分母和逐题变化，保留失败、限流、超时与降级样本。

## 工作区任务

[题本](../backend/evals/workspace.json)按任务族组织。`single_tool` 指单文件自主查找，可能先列目录或搜索再读取，不限定只调用一次。`multi_tool` 指工作区分析。先检查夹具、问题和评分字段，再决定是否通过真实 API 和 Worker 执行。

```bash
"$PY" scripts/evaluate_agent_tasks.py --validate --output "$OUT/workspace-check.json"
```

[执行入口](../scripts/evaluate_agent_tasks.py)返回 `validated_only` 仅表示题本结构有效。实测时改用 `--execute --base-url "$API" --email "$ACCOUNT" --output "$OUT/run/report.json"`，确认当前数据库、API 和 Worker 均指向同一隔离部署。账号须有可用在线模型，知识题须匹配指定版本及原文位置。可先用 `--case-ids S01,S02` 跑子集，完整实测去掉子集参数并更换输出目录。

[执行器](../scripts/agent_task_batch_runner.py)检查调用与证据、产物下载、文件版本及审批，可能创建和清理临时项目。对照[评分实现](../backend/app/services/agent_task_evaluation.py)核对各项业务条件，部分完成和跳过均不算完整通过。新运行在 `fact_diagnostics` 单列严格匹配漏项的数字等价候选和需人工复查的事实编号。数值形式差异、疑似子串误判或人工判定的同义表达都不改变原始 `checks` 与得分。已有完整报告可交给 `--result workspace=路径`。需要详细分析时，给执行入口传 `--results 路径 --output 新文件`。

## 外部工作流

[清单](../backend/evals/public/workflows.json)逐题提供中文需求、检查要点与原题标识。`sources` 固定仓库、版本、许可证、依赖和评分入口。下列命令仅准备和分发材料，不运行上游代码、外部服务或裁判。

```bash
python3 -m scripts.public_workflows
python3 -m scripts.public_workflows --download
python3 -m scripts.public_workflows --check
python3 -m scripts.public_workflows --id toolathlon-invoice-org
python3 -m scripts.public_workflows --id atlas-68940d8355faa0b720f0b485
python3 -m scripts.public_workflows --id tau2-retail-0
```

默认只检查元数据。[加载器](../scripts/public_workflows.py)在 `.runtime/public-workflows/` 按版本缓存 30 份任务说明、Atlas Parquet 和两份 τ² 任务文件。`--check` 会加载全部 130 题，加载成功仅说明找到了相应材料。单题默认输出 `agent` 视图。只有隔离的模拟用户可取 `--role simulator`，评分进程单独取 `--role evaluator`。这两个选项仅控制导出内容，运行时仍要隔离进程和目录，不能把完整下载缓存挂给助手。

| 来源与许可 | 助手可见内容 | 在固定上游版本中运行与核验 |
| --- | --- | --- |
| [Toolathlon](https://github.com/hkust-nlp/Toolathlon/tree/702e7ff5a0c49c341097642e42218431fca19018)，MIT | 原始 `docs/task.md` | 在 `tasks/finalpool/{source_id}/` 查 `task_config.json`，对照清单的 `servers` 和 `setup` 准备模拟服务、初始化和所需文件。上游注明公共服务暂停，需按本地容器说明配置，使用 `scripts/run_single_containerized.sh` 指定任务、输出和模型。评分调用各题 `evaluation/main.py`。本地仅提供入口，不分发附件和评分代码。 |
| [MCP-Atlas](https://huggingface.co/datasets/ScaleAI/MCP-Atlas/tree/8c563b55d7c967755f474299848049834d624617)，ScaleAI，CC BY 4.0 | 按 `TASK` 取 `PROMPT` 与 `ENABLED_TOOLS` | 在[官方工具环境](https://github.com/scaleapi/mcp-atlas/tree/a0b3c97962e5b5e5b5dd7c519cdd699e9804ac16)部署 Docker 与 TypeScript 服务，按选中 ID 生成本地 CSV 给 `run_eval.py --input`。另用 `services/scoring/score_claims.py` 比对回复与 `GTFA_CLAIMS`，分别看断言覆盖和不同阈值的通过率。参考轨迹不导出。 |
| [τ²-bench](https://github.com/sierra-research/tau2-bench/tree/9826b62bc1ef4d00e70339c0d84a083d7e35ec79)，MIT | 领域与空对话，由用户模拟器根据私有目标生成实际发言 | 零售 42、航空 28。按 `领域/题号` 选择各自的 `tasks.json`，使用同版本领域政策和模拟数据库，运行 `tau2 run --domain 领域 --task-ids 题号` 并配置双方模型。按题中 `reward_basis` 由上游评分器核验数据库、沟通内容或自然语言条件。 |

新增 τ² 题按固定上游顺序对每个领域分别使用 Python `Random(20261231).shuffle`，跳过旧题以及归一化空白、大小写后重复的用户目标，依次取零售 18 和航空 12，末 4 和末 2 题划入测试。只在隔离模拟器执行。项目的本地对照由 Python 3.11 使用 Auto 的规划提示与预检，Python 3.13 在禁网环境运行官方内存模拟器，沿用用户与裁判提示。双方用 deepseek-flash，温度 0、top_p 1，关闭思考，要求额外判分时用独立上下文的低强度思考裁判。每次决策最多一个工具，按官方严格回放评分。保留官方 100 事件、10 次工具错误和 600 秒超时边界，参与方累计 524,288 token 为本地费用保护，单次输出最多 1,024 token，独立裁判最多 4,096 token。旧 35 次参与请求限制仅供历史对照，裁判请求另计。该对照不经过完整 Worker。

中文概述与分组由项目整理。数据、框架和第三方附件的授权可能不同，重新分发前核对[第三方说明](../third_party/README.md)。真实服务、付费模型或不可用素材缺失时标记未运行，不用参考动作补全被测轨迹。

## 首步工具规划

[BFCL v4 清单](../backend/evals/public/bfcl.json)固定 Apache-2.0 来源和版本。单函数、多候选、同函数并行、多函数并行及无关请求各 16 题。新增样本按每类上游原序独立执行 Python `Random(20261231).shuffle`，排除本项目原题及早期 120 题清单（`efa2820`），沿用敏感内容过滤、输入完整性、Schema 校验及参考调用最多 5 次的单轮范围。每类取首批 10 题，末 2 题归测试。

```bash
"$PY" -m scripts.public_bfcl --download
"$PY" -m scripts.public_bfcl
```

[脚本](../scripts/public_bfcl.py)下载后预演请求，第二条只用本地缓存，均不调用模型。付费实测在已有缓存时另传 `--deepseek-fd`，每题一次请求，关闭思考。默认新建 `.runtime/public-bfcl/result.json`，也可用 `--output` 指定新文件。评分只核对首步选择、调用次数、参数及应否调用，不实际执行样本函数。

## 记忆检索

[LongMemEval 清单](../backend/evals/public/memory.json)使用 MIT 许可的 cleaned Oracle 版本，保留知识更新、跨会话、单会话用户信息和时间推理原题各 10。跨会话及时间推理各从剩余合格样本独立运行 `Random(20261231).sample(pool, 10)`，末 2 题归测试。原 40 题、新 20 题分别生成干扰池、记录编号与排序，避免改变早期输入。[脚本](../scripts/public_memory.py)将用户历史和每题 20 条干扰项放入隔离库，检查在 4,000 字符内实际注入的证据。分别看全部命中、任意命中、证据召回和注入总量，不据此评价最终回答。

```bash
"$PY" -m scripts.public_memory --download
"$PY" -m scripts.public_memory --output "$OUT/lexical.json"
python3 scripts/public_benchmarks.py --result memory="$OUT/lexical.json"
```

第一条下载并运行词法对照。第二条使用缓存。要比较混合召回，可在第二条改用新输出路径并加 `--siliconflow-fd`，嵌入调用会计费。仅发送固定样本去重后的用户原文、记录标题和查询，每批至多 8 条，调用失败即停。

## 自动规划和恢复

[Auto 题本](../backend/evals/auto.json)的 `known` 6 题和 `holdout` 12 题都归开发组，`recovery` 6 题归测试组。[执行脚本](../scripts/evaluate_auto_deepseek.py)默认模拟模型响应，在临时 SQLite 工作区走真实 Worker、只读文件工具与词法取证。离线通过仅说明链路可运行。

```bash
for suite in known holdout recovery; do
    "$PY" -m scripts.evaluate_auto_deepseek --suite "$suite" >"$OUT/$suite.json"
done
python3 scripts/public_benchmarks.py --result auto="$OUT/recovery.json"
```

Auto 评分第 2 版（`scoring_version=2`）核对规划、历史、工具与读取范围、证据、短答、引文、完成度、事件与落库一致性。最终回答不再请求额外审核，引用标签通过不能证明结论正确。旧版（如 `94d3bc6`）无评分版本字段，按原有审核项复核，不回填新成绩。任何题失败可能导致命令非零退出，仍应保留报告。

默认 `fault_mode=fixed` 在题本指定的查询工具注入故障。若模型先选其他路径且未触发故障，即使答案正确也不能算作通过恢复要求。`recovery` 套题额外要求首步命中指定故障并在下一轮自主换路。

可单独用 `--dynamic-fault` 诊断实际首选路径。此时 `fault_mode=first_discovery`，三套中只跑 2、3、6 道故障题。首次实际执行列表或搜索时才绑定本题故障工具，不提示模型如何选择。按全部诊断题分别报告触发、未触发、收到反馈后自主换路命中目标、后续规划读取正文及完整交付。允许换路前有其他步骤。诊断和默认成绩不得混算，同一套题需分次复核。

```bash
"$PY" -m scripts.evaluate_auto_deepseek --suite recovery --dynamic-fault >"$OUT/dynamic-recovery.json"
python3 scripts/public_benchmarks.py --result auto="$OUT/dynamic-recovery.json"
```

诊断链 `trajectory` 记录实际工具调用、定位是否命中、读取目标序号以及计算步骤数量。故障轨迹的 `planned` 仅核对发现和读取动作，不能据此判断计算请求。`path` 分别列出目标正文读取、同名定位后成功读取、计算调用及取得结果的次数。`diagnostics` 记录上下文补查新增数、计算是否进入最终提示和引用。计算器只允许本地 `calculation.compute`，不能替代原文证据。全文未命中但经同名定位后换路读到目标的情况只作诊断，不计入严格的换路命中。

单独加 `--thinking` 仍离线。付费实测使用受控 `DEEPSEEK_API_KEY` 和 `--deepseek`，此专项仅在加 `--thinking` 时为最终生成开启思考。[默认外发预算](../scripts/evaluation_budget.py)每次最多 20,000 字节。默认不按累计请求次数截断，报告中的 `null` 表示未配置该上限，仍受运行时间、有效进展和令牌预算约束。费用授权限定次数时传 `--max-requests`。历史对照使用 `--budget legacy`（7 次、20,000 字节）或 `--budget extended`（16 次、65,536 字节），应另列结果。

## 个人跟进离线回放

[四条开发委托](../backend/evals/personal_followup_v1.json)各含 7 个时点，[两条测试委托](../backend/evals/personal_followup_transfer_v1.json)各含 4 个时点。[离线脚本](../scripts/evaluate_followup.py)回放明示规则 `A`，开发组另有预录响应 `recorded`。测试组没有预录响应，明确传 `--strategy A`。

```bash
"$PY" scripts/evaluate_followup.py --output "$OUT/followup.json"
"$PY" scripts/evaluate_followup.py --dataset backend/evals/personal_followup_transfer_v1.json \
    --strategy A --output "$OUT/transfer.json"
python3 scripts/public_benchmarks.py --result personal="$OUT/followup.json" --result personal="$OUT/transfer.json"
```

按委托核对全部时点的提醒、静默、引用、重复及资料失效。付费对照使用[官方模型入口](../scripts/evaluate_followup_deepseek.py)，在授权进程提供 `DEEPSEEK_API_KEY`，传 `--deepseek --suite followup --rounds 1 --output 新文件` 或将套题换为 `transfer`。不要把回放和真实模型混算。

### 浏览器验收持续跟进

[浏览器脚本](../scripts/followup_browser_e2e.py)需本机可建临时库的隔离 `TEST_POSTGRES_URL`、Python Playwright、Chromium 和空闲端口 55447、55448。可用 `LAB_CHROMIUM` 指定浏览器。先在 `frontend` 运行 `npm run build`，再从仓库根运行 `backend/.venv/bin/python scripts/followup_browser_e2e.py`。脚本启动临时 API 和前端，通过真实 Worker 验证提醒、来源恢复、暂停停止、个人方法预览及回退，结束后清理临时库。账号、资料与模型响应均为模拟。

## 专项验证

以下操作按具体部署和功能单独验证，不增加 400 题的分母。

### 项目知识库检索与回答

先固定实际项目的文档修订、索引版本和分块。仅在授权的隔离数据副本上运行，导入会写库，重排、生成和独立评审可能产生费用。

1. 给[题本导入器](../backend/scripts/import_rag_gold_set.py)传 `--user-id`、`--knowledge-base-id` 和 `--fixture` 指向自备标注文件，保存返回的 `eval_set_id`。
2. [检索矩阵](../backend/scripts/run_rag_eval_matrix.py)使用相同用户与知识库 ID，加 `--eval-set-id`、`--top-k 20` 和 `--output`。比较向量、词法、混合及精排的命中、证据覆盖、名次、耗时和失败。另查负例误入和多证据是否全部可见。
3. [端到端验证](../backend/scripts/run_rag_e2e_eval.py)使用上述三个 ID 和新输出路径。可指定 `--model`、`--judge-model`，加 `--verify-claims` 核验结论与局部引用。分开报告召回、回答正确性、引用支持和缺评，不把引文格式通过当成事实正确。

需要校准过滤条件时，给[校准脚本](../backend/scripts/calibrate_knowledge_retrieval.py)传 `--account` 与一组或多组 `--pair 开发题本 留出题本`。按文档分开开发与留出，保持相同索引版本。[单库百题流程](../backend/scripts/run_rag100_acceptance.py)需要 `--base`、`--user`、`--corpus`、`--fixture` 和 `--output-dir`，使用外部审核材料和独立结果目录。

### 自备公开语料清单

[SQuAD 检索](../backend/scripts/public_rag.py)和[原文短答](../backend/scripts/public_rag_answer.py)默认只预览，不再依赖仓库内的历史题本或报告。两者实跑都需显式传 `--manifest`。清单的 `url` 必须是脚本固定的 SQuAD v1.1 地址，`libraries` 按库、文章标题组织。每库三篇、至少百段，每篇用 `paragraphs` 记录段数，`questions` 将五个题号映射到互不重复、从零开始的原文段号。

- 本地预演传 `--mock 本地语料.json`。回答脚本还需 `--retrieval 对应的真实检索报告.json`，不能接模拟检索结果。可用 `--evidence` 校验本地原文，保留的证据不要提交。
- `--live` 会联网和计费。检索使用 `--key-file` 指向受保护的凭据文件，回答使用 `--key-fd` 接收匿名管道。检索报告从标准输出另存，按相同语料和题序核对引用段、短答匹配和失败原因。

### 调度、恢复和运行时

- [跟进停机回放](../backend/tests/test_followup_postgres.py)与[计划测试](../backend/tests/test_workspace_schedules.py)验证同一时槽重放、漏跑合并、超期与撤权。结合[审批回执](../backend/tests/test_schedule_research.py)核对没有重复写入。
- [聊天恢复](../backend/tests/test_chat_tool_recovery_postgres.py)与[沙箱会话](../backend/tests/test_sandbox_sessions.py)检查断线、接管、幂等、版本冲突与下载。按[沙箱部署条件](../deploy/SANDBOX.md)另验真实容器取消与恢复。
- [知识索引恢复](../backend/tests/test_knowledge_recovery_postgres.py)需隔离的 `TEST_POSTGRES_URL` 与 `KNOWLEDGE_REDIS_URL`。[证据预算](../backend/tests/test_evidence_context.py)和[引用核验](../backend/tests/test_citation_audit.py)可检查裁剪、来源编号与引用边界。
- [并行分析](../backend/tests/test_branch_analysis.py)在相同权限、资料和交付目标下比较原文定位、下载内容、正式写回次数、端到端耗时和用量。模拟服务无法预测真实模型的速度和账单。

从仓库根用 `"$PY" -m unittest -v backend.tests.test_workspace_schedules` 等模块名运行。数据库用例先配置隔离实例和建库权限，核对执行数量与跳过原因。部署后的浏览器冒烟与数据库恢复操作见[后端开发指南](../backend/README.md)。
