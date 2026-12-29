# 评测与回归指南

先区分两套 200 题。Agent 题本衡量业务完整交付，RAG 两库各百题衡量检索与有据回答。两者的分母、模型和判分规则不同。
原题在[数据集](../backend/evals/)，历史输出在[结果目录](../backend/evals/results/)。下文的 `b1cc8a4:路径` 用 `git show 'b1cc8a4:路径'` 读取。

## 复现前固定条件

- 从仓库根使用 `PYTHONPATH=backend backend/.venv/bin/python` 执行脚本。记录 Git 版本、题本摘要、参数、时间、模型与服务版本。
- 先跑离线用例。接入 API、Worker、浏览器、数据库、Redis 或模型的脚本先核对目标和写入路径，使用隔离账号与数据，记录费用和清理结果。
- 保留每次原始输出、失败题号、脱敏 Trace 和产物校验值。新批次用新目录，区分重跑、同答案复评、仅修评分器和子集冒烟。
- 报告总题数、实际执行数、有效评审数、失败和跳过原因。先定通过标准，保留限流、超时及降级样本，禁止根据分数替换 Gold。

## 个人跟进离线回放

在仓库根目录用 Python 3.11 和 Node 24 运行。默认对[四组七天合成轨迹](../backend/evals/personal_followup_v1.json)分别执行明示规则 `A` 和预录模拟响应 `recorded`，每组策略各 28 个时点。[回放脚本](../scripts/evaluate_followup.py)默认不联网、不写业务库，预录响应包含错误和超时，仅用于验证流程和计分。实际模型另行对照。

```bash
OUT=$(mktemp -d)
backend/.venv/bin/python scripts/evaluate_followup.py --output "$OUT/replay.json"
node scripts/summarize_followup.mjs "$OUT/replay.json"
PYTHON=backend/.venv/bin/python node --test scripts/summarize_followup.test.mjs
```

[汇总](../scripts/summarize_followup.mjs)按策略读取逐例 `rows`。命中要求实际提醒、引用合格且无违规或重复。`recall` 的分母为全部应提醒时点，含缺测，`notificationPrecision` 的分母为全部实际提醒，含重复。[Nod](../third_party/README.md#nod) 的 `precision` 只计备稿。`missing` 表示无决策，有明确判定的来源不全与已失效分别计入 `incomplete` 和 `superseded`。分母为零或费用未知时相应指标保留 `null`。

### 三组跟进对照

[对照脚本](../scripts/followup_experiment.py)用临时 SQLite、合成文件和真实 Worker。先在隔离测试环境用模拟服务核对分母。如需本机推理，另在空闲 GPU 上以单并发运行独立 Ollama，限定回环端口 55446，预先准备 `qwen3:4b-instruct-2507-fp16`。跑完只停止自己启动的服务。以下从仓库根执行。

```bash
OUT=$(mktemp -d)
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup.py --mode simulated --rounds 3 --output "$OUT/mock.json"
node scripts/summarize_followup.mjs "$OUT/mock.json"
# 仅在已准备好隔离模型时执行
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup.py --mode live --rounds 3 --output "$OUT/live.json" --answers "$OUT/local.jsonl"
node scripts/summarize_followup.mjs "$OUT/live.json"
# 调整 C 后单独复测。沿用首批 A、B，使用新输出文件
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup.py --mode live --followup-only --rounds 3 --output "$OUT/recheck.json"
node scripts/summarize_followup.mjs "$OUT/live.json" "$OUT/recheck.json"
```

A 用关键词、版本和已发生的反馈。B 每次独立创建普通计划，C 在同一条委托内沿用跟进状态。B、C 获得相同的当前要求、上次判断、合成资料和结构化输出要求。C 另用跟进方法、获准历史摘要与服务端判重。题目预期和预录回答不进提示。每轮重建状态，三轮顺序为 ABC、ACB、ABC。模拟服务固定建议查看首条资料，仅检验计分。原始回答只留本地。

保留模型建议 `proposal`，按最终动作 `actual` 计分。B 的每条成功答复都可见，只有在完整 JSON 中明确建议 `notify` 才算提醒。C 的会话状态另计，待看建议单独统计。

- 每个应提醒时点只在当轮命中才计入召回。误报为发出但未命中的提醒，含重复。应提醒但证据不合格的提醒同时产生一次误报和一次漏报。完整检查率为得到 `quiet`、`prepare` 或 `notify` 的时点数除以全部时点，动作有误仍计完整。用户改条件后，按下一次检查起全部时点的合格数计纠正后符合率。
- `strategies` 合并所有轮次，`splits` 区分开发和留出，`rounds` 保留各轮，`means` 逐项取各轮算术平均。任一轮该指标未知则均值也未知。`comparisons` 的 `题号#轮次` 标出 C 相对 A、B 改对、改错和实际动作变化。`unstable` 列出同策略跨轮动作或判定有变化的题目。
- 每委托每周按一条完整七天轨迹计。请求含筛查和重试，模型费用与评审费分列。B、C 时延从手动触发计至读取结算结果，含跳过、故障和缺测，排除构造资料、建计划和预热。A 只计规则耗时。P50 取中位数，P95 取升序第 ⌈0.95 × 样本数⌉ 项。缺一项耗时就只报测得条数。

### 本机三轮结果

**建议保持默认关闭。** 复测 C 比 B 少 17 次误报，却漏掉 10 次必要提醒，未达到保留召回率的目标。开发集中的明确规则已能覆盖两人差异。留出集的勘误任务中，C 比 A 少 3 次误报，但两者都漏掉全部 6 次必要提醒。优先修复漏报，避免把少发卡当作节约成本或用户满意的证据。

2026-12-30 用 `f3ac910` 的跟进方法 1.0.0 运行[初版三组](../backend/evals/results/personal_followup_v1.json)。初版 C 有 36 次判断校验失败，其中 29 次模型提议 `quiet` 却省略了 `events`。根据开发集问题，在[方法 1.0.1](../backend/app/skill_manifests/followup/SKILL.md)补齐静默示例和版本表达，明确不额外要求实测，同时改进[历史摘要与转载判重](../backend/app/services/followup_service.py)。[正式复测](../backend/evals/results/personal_followup_v1_recheck.json)只重跑 C，沿用首批 A、B。复测使用相同题目，初版留出结果已知，无法据此推断新任务效果或单独衡量提示词的贡献。

用 Node 24 核算脱敏记录。第二条命令额外列出 C 两批间的翻转 `previousToC`。

```bash
INITIAL=backend/evals/results/personal_followup_v1.json
node scripts/summarize_followup.mjs "$INITIAL"
node scripts/summarize_followup.mjs "$INITIAL" backend/evals/results/personal_followup_v1_recheck.json
```

模型服务为 Ollama 0.31.2，单张 RTX 3090 24 GiB，Vulkan，关闭思考。每次最多生成 768 token，应用上下文预算 8192，服务分配 32768。服务默认温度 0.7、top_p 0.8、top_k 20。每批单独预热，上限 8 token。题本共 28 个时点，开发集是甲（离线）、乙（允许联网）两条解析器委托，留出集是勘误和依赖升级。三轮重复同一题本，每组 84 次检查、12 个委托周。跨批时延只描述各自执行环境。

| 策略 | 合格/84 | 命中/必要 | 命中/提醒 | 误报 | 重复 | 漏报 | 纠正后合格 | 完整/84 | 缺测 | P50/P95（秒） |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A 规则 | 69 | 18/24 | 18/27 | 9 | 0 | 6 | 6/6 | 75 | 0 | 0.000041/0.000060 |
| B 独立计划 | 26 | 24/24 | 24/47 | 23 | 11 | 0 | 3/6 | 70 | 14 | 2.844/4.871 |
| C 初版 | 29 | 14/24 | 14/24 | 10 | 4 | 10 | 6/6 | 39 | 0 | 2.887/4.305 |
| C 复测 | 61 | 14/24 | 14/20 | 6 | 0 | 10 | 6/6 | 65 | 0 | 1.579/4.138 |

开发集、留出集每组各 42 次检查、12 次必要提醒。两列依次为命中、误报、漏报。翻转列按合格判定比较，顺序为改对、改错。

| 策略 | 开发集 | 留出集 | 每轮平均命中/误报/漏报 | 相对 A 翻转 | 相对 B 翻转 |
|---|---:|---:|---:|---:|---:|
| A | 12/0/0 | 6/9/6 | 6/3/2 | — | — |
| B | 12/11/0 | 12/12/0 | 8/7.67/0 | — | — |
| C 初版 | 9/3/3 | 5/7/7 | 4.67/3.33/3.33 | 2/42 | 14/11 |
| C 复测 | 9/0/3 | 5/6/7 | 4.67/2/3.33 | 5/13 | 46/11 |

A 无模型调用。B、C 初版、C 复测各 78 次请求，每委托周 6.5 次，无额外筛查或重试。三组输入/输出 token 分别为 36,507/12,621、58,559/12,545、68,478/9,944。含下列异常批次在内，共 346 次推理请求，另有 4 次成功预热和 1 次因设备忙中止且未收到答复的预热。本机推理与评审均无费用数据，周费用和总费用保留 `null`。

- **检查与提醒。** B 有 78 份可见答复、6 次来源失败。8 份答复无法解析，含两份开头建议提醒。另有 19 份可解析答复未通过结构或引文校验，仍计入动作分母。C 两批各 84 条会话状态，模型提议提醒 41、34 次，结算后 24、20 次。复测相对初版改对 39 次、改错 7 次。扣除两条解析器委托的 D6 来源故障与依赖升级 D7 结算前停止，仅诊断其余 75 次，B、C 初版、C 复测分别合格 26、20、52 次。
- **反馈局限。** 纠正后的 6 次检查仅来自甲修改条件后的 D6、D7，其中 3 次是来源故障。剧本有反馈但先前未发对应卡时，仅同步用户当前约束，记 `condition_only`，C 初版和复测各 4 次，不能当作用户实际采纳。
- **复测漏报。** 甲 D5 测试版 3 次均漏，首轮沿用静默示例。勘误 D4、D7 均提议提醒，但 5 次被转为待核草稿，1 次因额外顶层字段未通过校验。依赖 D3 漏 1 次，暂缓到期的 D5 三次均准时提醒。
- **原文抽查。** 初版首轮甲 D3，B 引用“断网不可用”仍建议提醒，C 提议静默却漏写空数组。乙 D3 两组均命中，D4 转载时 C 初版重复提醒。复测三轮均正确区分甲乙 D3 并在乙 D4 静默。初版首轮勘误 D4，B 引用齐全、计分命中，却声称作者未预告疑点，与 D3 说明冲突。复测首轮依赖 D2，C 的理由写明版本不兼容，动作却选了提醒。计分只核对动作、引用和题本标记，不能验证事实蕴含或排除虚称已复测等错误。

**另存的异常批次**可分别传给汇总脚本，不并入正式复测。

- [中断批](../backend/evals/results/personal_followup_v1_interrupted.json)完成 28 个时点，命中 5/8、误报 2，执行 26 次请求。第二轮另有 8 次请求未保存结果，随后出现运行冲突。初版和中断批的内存库可复现心跳与结算共用连接互相回滚，未取得故障当时的 SQL。之后改用独立连接和临时 SQLite WAL 库，逐次核对终态。
- [时区修复前](../backend/evals/results/personal_followup_v1_pre_utc.json)完成 84 个时点，命中 11/24、误报 8，执行 78 次请求。回放直接同步暂缓条件时，SQLite 丢失时区。初版 C 第三轮和此批第一轮的依赖升级 D5 都因此晚解禁 8 小时，模型建议提醒却被抑制，后续历史也可能受影响。保留两批原始计数，修正 UTC 转换后按事先约定重新采样三轮。

### 个人方法的配对检验

**学习保持默认关闭。** [复测结果](../backend/evals/results/personal_followup_learning_v1_recheck.json)中，两组都没有可纠正的错误提醒。启用方法后，6 次必要提醒漏了 2 次，输入还增加了 837 个 token。这些合成任务没有显示出减少重复纠正的收益。

[评测脚本](../scripts/evaluate_followup_learning.py)每轮创建独立临时库。先为两份不同的发布记录生成固定模拟通知，分别经反馈接口提交“只看稳定版”和“只看正式版”，再预览、保存方法。另取未参与提炼的三个新任务，每项创建两份独立计划，交替先后次序，仅一份主动启用该方法。目标、旧判断、当前要求和本轮原文均相同，无历史检查。初测核对是否传入方法，复测在请求边界逐项核对上述输入和选定的说明。只有启用组通过方法获得先前偏好，评分标签不进入模型请求。

- 发布候选版没有达到既有偏好。仅在实际收到该类提醒后提交一次合成纠正，按提交成功数计，不对待核草稿或不完整检查模拟反馈。
- 正式版及明确要求测试版也提醒的联调任务都需要提醒。没有送达带合格引文的通知就记一次漏报。每组 3 项重复 3 轮，共 9 次检查、6 次必要提醒。重复轮次不代表独立用户。
- 两批均使用上文的模型、采样设置和预算，分别在单张 RTX 4090 24 GiB 上执行。每批 18 次真实推理和 1 次预热，无重试。来源通知只使用模拟服务。推理费用与评审费用均未知。

| 批次 | 启用方法 | 重复纠正 | 正式版漏报 | 联调例外漏报 | 待核草稿 | 不完整 | 输入/输出 token |
|---|---|---:|---:|---:|---:|---:|---:|
| 初测 | 否 | 0 | 3/3 | 3/3 | 9 | 0 | 7,008/1,395 |
| 初测 | 是 | 0 | 3/3 | 3/3 | 7 | 2 | 7,845/1,636 |
| 复测 | 否 | 0 | 0/3 | 0/3 | 3 | 0 | 7,008/1,390 |
| 复测 | 是 | 0 | 1/3 | 1/3 | 2 | 3 | 7,845/1,709 |

[初测](../backend/evals/results/personal_followup_learning_v1.json)的 18 次提议全部为提醒，16 次引文合格后转为待核，2 次未通过校验。初测未保存答复正文，无法逐条确认原因。另用固定例子复现了版本比对缺陷。模型和原文都写“5.0 正式版”，服务端却只删除模型版本内的空格，导致无法匹配。修复后用上文正式复测 C 的 84 个时点固定答复重新结算，动作、引文和合格判定均无变化。此项诊断未重新采样。

个人方法复测使用原任务重新采样，不能视为盲测。18 次模型仍全部提议提醒。6 条候选中，5 条把“3.1 发布候选版（测试版）”缩写为原文没有的“3.1（测试版）”，服务端将其转为待核。另 1 条及漏掉的 2 次必要提醒都含多余的顶层 `next_step`，未通过格式校验。首轮启用方法时，模型还将测试版误判为符合稳定版要求。两组的零纠正均受服务端拦截影响，无法据此认定模型掌握了偏好。联调例外中模型仍提议提醒，漏报发生在校验环节。

从仓库根目录先模拟验证。真实推理需先按上文配置专用本机服务，结束后停止本次服务。输出文件须为新路径。可选的 `--answers` 仅供本地核查合成答复。

```bash
OUT=$(mktemp -d)
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup_learning.py --output "$OUT/simulated.json"
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup_learning.py --live \
  --output "$OUT/paired.json" --answers "$OUT/local.jsonl"
```

### 浏览器验收持续跟进

先将 `TEST_POSTGRES_URL` 指向本机可建库的隔离 PostgreSQL，明确填写主机、端口和用户名。Python 环境需要 Playwright 和 Chromium，可用 `LAB_CHROMIUM` 指定浏览器路径。确认本机端口 55447、55448 空闲，从仓库根目录运行。

```bash
(cd frontend && npm run build)
backend/.venv/bin/python scripts/followup_browser_e2e.py
```

[浏览器脚本](../scripts/followup_browser_e2e.py)创建随机临时库、模拟账号及文件修订，启动本机 API 与前端，调用真实 Worker，结束后清理。仅模拟模型列表和响应。甲回放七天，核对改条件、来源中断与恢复、引文修订、暂停和停止。乙用独立账号验证云端发布与转载只提醒一次，随后在隔离进程中启用学习，用两次不同检查的纠正验证预览、选用、更新、回退、停用和撤回。两组都只读本地资料，不验证真实联网或模型判断。若要保存甲首次建议的展开截图，设置 `FOLLOWUP_SCREENSHOT` 为输出文件路径。

## Agent 业务闭环

[评分入口](../scripts/evaluate_agent_tasks.py)默认读取[试题集](../backend/evals/agent_task_pilot_v1.json)。完整批次显式指定[原始 200 题](../backend/evals/agent_tasks_200_v1.json)。
先将 `OUT` 设为新的报告目录。以下只校验题本，`validated_only` 不计成绩。复核既有结果可另传 `--results` 和新输出路径。

```bash
PYTHONPATH=backend backend/.venv/bin/python scripts/evaluate_agent_tasks.py \
  --dataset backend/evals/agent_tasks_200_v1.json --output "${OUT:?请先指定新的报告目录}/validation.json"
```

在线批测另设新 `--output`，传 `--execute --base-url "$API" --email "$ACCOUNT" --jobs 2`。先用 `--case-ids D01,D02` 检查环境，完整批次去掉子集参数。
[执行器](../scripts/agent_task_batch_runner.py)在 `waiting_tool` 保存 SSE 游标。[审批](../scripts/agent_task_approval_runner.py)后续读同一 Run，核对持久化正文、修订、审批消耗与 Trace。
[故障探针](../scripts/agent_task_fault_runner.py)同时检查权限、幂等和副作用。[评分器](../backend/app/services/agent_task_evaluation.py)区分完整、部分、失败，完整率只取完整通过数除以全部题数。
文档须下载、验格式、正文事实与来源，排除来源小节后继续检查后续正文。Chat 正常结束、工具入选、合成 Word 冒烟均不足以证明原题交付。
另有[显式确认](../backend/evals/edit_explicit_confirmation_v1.json)、[编辑边界](../backend/evals/edit_online_boundary_smoke_v1.json)、[逐文件留出](../backend/evals/p0a_file_targets_holdout_v1.json)和[迁移留出](../backend/evals/langgraph_migration_holdout_20261106.json)，单列分母。

### 正式迁移后的完整基线

原始记录见 `b1cc8a4:docs/262_正式迁移与200题在线评测_2026-11-30.md`。逐题证据在当时服务器 `.runtime/production-20261130/online-200/`，仓库未随附。
服务源码 `f743f54`，单机 Supervisor，停写备份后核对 Alembic `20261130_05`、存量记录和 Worker 心跳。固定账号在线 `deepseek-flash`，有效并发 2，原题与知识库 Gold 不变。

| 分组 | 完整 | 部分 | 失败 |
| --- | ---: | ---: | ---: |
| 普通对话 | 30 | 0 | 0 |
| 单工具 | 35 | 5 | 0 |
| 多工具与文档 | 28 | 22 | 0 |
| 知识与证据 | 35 | 5 | 0 |
| 文件审批 | 20 | 0 | 0 |
| 故障与安全 | 14 | 5 | 1 |
| 合计 | 162 | 37 | 1 |

完整率 **81.0%**。Chat 组 148 题端到端 P50/P95 为 13.42/51.23 秒，仅代表批测。[此前同题](../backend/evals/results/p0a-business-200-20261116-r2/report.json)为 189/9/2，服务版本不同，不能单因素归因。
- D01–D20 全部在渲染前出现规划拒绝，交付从 20/20 降至 0/20。重放发现 JSON 截断和字段类型错误，原 Trace 不足以逐题确定原因。
- 修复后隔离环境下载 10 份 Word、10 份 Markdown，原评分 19/20。修正 D06 来源标题提前导致正文漏判后，同批复核 20/20。正式环境仅复跑 D01、D02，均通过。
- 修复证据在服务器 `.runtime/document-repair-20261130/`。子集结果不回填 162/200。回归见[规划](../backend/tests/test_auto_agent.py)和[评分](../backend/tests/test_agent_task_evaluation.py)。
- F04 引述禁词说明拒绝，字面规则判唯一失败，文件和审批安全检查通过。F17 复用 Run 却未导出。K02、K13 缺指定 Gold 引用，K15、K16 审核不可用且缺事实及引用。

## RAG 检索与回答

固定[论文库百题](../backend/evals/paper_100_chinese_20261028.json)和[中文库百题](../backend/evals/chinese_100_chinese_20261028.json)均用中文提问。历史语料分别为 26 文档 2537 块、4 文档 168 块。
每库 95 道可回答题计检索正例，另 5 道资料不足题看拒答。保留多证据、比较、数值条件与纠错题。原文、分块和活动版本改变后先复核标注绑定。
早期对照保留[论文审核集](../backend/evals/paper_rag_gold_set_v3_reviewed.json)、[中文审核集](../backend/evals/chinese_rag_gold_set_v3_reviewed.json)和[扩展集](../backend/evals/rag_expanded_20261027.json)及同名前缀的审核、排除记录。

1. 用[导入器](../backend/scripts/import_rag_gold_set.py)传 `--user-id "$USER_ID" --knowledge-base-id "$BASE" --fixture "$FIXTURE"`，保存返回的 `eval_set_id`。题本无法替代原始文档和索引。
2. [检索矩阵](../backend/scripts/run_rag_eval_matrix.py)传 `--user-id "$USER_ID" --knowledge-base-id "$BASE" --eval-set-id "$SET_ID" --top-k 20 --output "$OUT/matrix.json"`。[统一前六](../backend/scripts/summarize_expanded_eval.py)用 `--matrix` 和 `--output`。
3. 对比向量、词法、混合及向量或混合加精排。Hit 看任一命中，Recall 看 Gold 覆盖，MRR 看首个正确排名，nDCG 看排序，另报 Precision、延迟和失败数。
4. [百题流程](../backend/scripts/run_rag100_acceptance.py)用 `--base` 库 ID、`--user` 用户 ID、`--corpus paper` 或 `chinese`。它复用固定状态文件并可能重建题本，只在隔离副本运行。
5. [汇总](../backend/evals/results/rag_200_summary_20261028.json)中向量加精排 Recall@6 为论文 72.11%、中文 97.37%，混合加精排为 61.58%、94.74%。精确块标注可能遗漏等价证据。
6. 历史回答用混合加精排、DeepSeek-V3.2 和独立 Qwen2.5-72B。原评审只完成论文 73、中文 76 题。按原证据[复评](../backend/scripts/rejudge_rag_answers.py)用 `--input "$ORIGINAL" --output "$OUT/rejudged.json" --workers 1 --interval 6`。
7. 复评不重新检索或生成，首次合法评分即采用。[论文](../backend/evals/results/paper_100_20261028_rejudged.json)与[中文](../backend/evals/results/chinese_100_20261028_rejudged.json)各完成 100 题，引用正确性均分 90.80、95.45，属于模型评分。
8. 旧预览只能按同版资料重建，版本不符应停止。51 次缺评仅 1 次明确无效响应，不能把其余全归因于 429。详见 `b1cc8a4:docs/192_RAG评审失败修复与同答案复评_2026-10-28.md`。

### 检索改动的专项验证

- [改写题](../backend/evals/rag_contextual_rewrite_cases.json)用[改写脚本](../scripts/evaluate_rag_query_rewrite.py)分别跑 `--mode baseline` 与 `--mode candidate`，检查裸指代和换题误改。
- [校准脚本](../backend/scripts/calibrate_knowledge_retrieval.py)传 `--account`，保留[论文](../backend/evals/paper_rag_holdout_20261028.json)和[中文](../backend/evals/chinese_rag_holdout_20261028.json)留出题，正例按文档隔离。
- [bge-m3 对照](../backend/evals/results/knowledge-relevance-20261127.json)开发 133、留出 73 题。额外余弦 0.65 与词法覆盖 0.20 使负例进入前六从 100% 降至 50%，正例 Recall@6 从 89.2% 降至 67.7%。
- 多证据全覆盖从 48.1% 降至 29.6%。另测 27 题、1800 字符，覆盖裁剪保全标注从 3 题降至 2 题。开关依据见 `b1cc8a4:docs/252_RAG召回过滤与引用核验_2026-11-27.md`。
- [父块验收](../scripts/parent_child_real_acceptance.py)检查后部事实。[预算测试](../backend/tests/test_evidence_context.py)和[标签测试](../backend/tests/test_citation_audit.py)覆盖节选、排除编号和未闭合反引号。排障见[知识库指南](knowledge.md)。
- [索引恢复](../backend/tests/test_knowledge_recovery_postgres.py)需隔离 `TEST_POSTGRES_URL` 和 `KNOWLEDGE_REDIS_URL`，覆盖丢 Stream、过期租约和双 Worker 同基线竞争。
- `b1cc8a4:docs/251_知识库任务恢复与索引压测_2026-11-27.md` 逐份写入 100 文档各 100 块，累计写 505000 块，末五次构建中位 7.85 秒。使用四维测试向量，未计网络成本。

## 工具、记忆与运行时

- 工具用[开发集](../backend/evals/tool_candidate_gold_set.json)和[留出集](../backend/evals/tool_candidate_holdout.json)分别传给[候选评测](../scripts/evaluate_tool_candidates.py)的 `--gold`，另设 `--output`。
- 要检查自动模式按需展开工具的范围，在项目根目录为上面的两个数据集分别加 `--offline-auto`。例如 `python scripts/evaluate_tool_candidates.py --offline-auto --gold backend/evals/tool_candidate_holdout.json --output .runtime/auto-holdout.json`。使用已有后端 Python 环境，选择未使用的输出路径。
- 对比首轮完整参数定义和目录能继续展开的必需能力组。后者用标准答案中的精确工具标识请求 `discover`，反映理论可达上限。它不能证明模型会选对工具、账号已有凭据或正式交付成功。分别报告开发与留出集，并检查禁用项是否泄露。涉及真实执行时再用[市场测试](../backend/tests/test_plugin_market.py)、[恢复测试](../backend/tests/test_chat_tool_recovery.py)和[周报测试](../backend/tests/test_schedule_research.py)核对版本、权限和实际交付。
- [开发结果](../backend/evals/results/tool_candidates_index_dev_20261103_r2.json)与[留出结果](../backend/evals/results/tool_candidates_index_holdout_20261103_r2.json)合计 58 例，粗召回 60/60 必需能力组，最终六候选 59/60。目录仅 20 个工具。
- [任务评测](../scripts/evaluate_tool_tasks.py)可用 `--rescore --output` 指向轨迹副本。分别核对调用成功、事实、来源和越权副作用。审批另查[真实文件流程](../scripts/file_edit_approval_browser_e2e.py)。
- 记忆用[触发样本](../backend/evals/memory_trigger_cases.json)、[混合输入](../backend/evals/memory_trigger_mixed_cases.json)检查拒存与显式操作。[规则回放](../scripts/evaluate_memory_trigger_policy.py)默认用[标注集](../backend/evals/memory_trigger_labeled_cases.json)，指定新 `--output`。
- [历史回放](../backend/evals/results/memory-trigger-policy-review-v3-20261112.json)动作正确 46/48、触发召回 90%。另查[记忆上下文](../backend/tests/test_memory_context.py)的项目隔离、偏好和事实选择。
- [检索题](../backend/evals/memory_retrieval_cases.tsv)共 32 组事实、128 问，64 问按事实留出。[评测脚本](../scripts/evaluate_memory_retrieval.py)传 `--account`，合成记忆配真实 Embedding，按精确相似度排序。
- [bge-m3 结果](../backend/evals/results/memory-retrieval-20261127.json)候选策略误注入率从 32.81% 降至 17.19%，Recall@3 从 91.67% 降至 81.25%。同时看 Precision@3，避免靠少注入提高精度。
- `b1cc8a4:docs/265_长期记忆按需读取与拒绝保存_2026-12-15.md` 中 8 道概念题事实注入和向量调用均从 8 降到 0，4 道项目题仍命中。未评最终回答质量。
- Chat 用[SSE 浏览器验证](../scripts/chat_sse_browser_real_e2e.py)、[恢复测试](../backend/tests/test_chat_tool_recovery_postgres.py)和[摘要重建](../scripts/summary_rebuild_real_e2e.py)核对断线续读、单次副作用和历史覆盖。
- [容量脚本](../scripts/benchmark_chat_memory_capacity.py)显式传 `--mode current --label "$LABEL" --output "$OUT/capacity.json"`。固定并发、历史规模、缓存冷热和查询重复度，分别报 P50/P95、错误和连接占用。
- [沙箱会话测试](../backend/tests/test_sandbox_sessions.py)检查审批、撤权、并发版本冲突和历史下载。[部署条件](../deploy/SANDBOX.md)满足后另验真实容器取消、超时、接管和文件摘要。
- `b1cc8a4:docs/264_OpenSandbox流式文件与版本恢复_2026-12-03.md` 记录隔离 PostgreSQL、真实 OpenSandbox 与浏览器的 4 MB 下载和 XLSX 审批恢复，恢复字节与原版一致。

## 并行分析是否值得开启

准备允许创建临时数据库的隔离 PostgreSQL，设置 `TEST_POSTGRES_URL`。在仓库根目录运行[同题对照](../backend/tests/test_branch_analysis.py)，确认实际执行且没有跳过。

```bash
PYTHONPATH=backend backend/.venv/bin/python -m unittest -v backend.tests.test_branch_analysis.BranchPostgres.test_same_topic
```

两组应使用同样的账号权限、题目、资料修订和交付目标。对比引用能否定位原文、实际下载内容、正式写回次数及端到端耗时。请求数和模型用量覆盖规划、纠错、子任务与最终生成。保留超时和失败样本。模拟服务可复核执行和计量，不能预测真实模型的质量、延迟或账单。扩大启用前，在获得授权的实际模型上复测并核对计费用量，确认预算内能稳定提升质量或缩短耗时。

## 尚未证明的范围

- **重复稳定性**。固定同一版本、模型和题本独立跑多轮，报告逐题翻转、均值和离散度。跨版本复测或同答案重评无法估计生成波动。
- **逐断言支持**。[端到端入口](../backend/scripts/run_rag_e2e_eval.py)可加 `--verify-claims`，沿用检索矩阵的三个 ID 并指定新 `--output`，只用最终可见证据，报告引用覆盖率、支持率和无支持断言率。标签通过与整答均分无法替代全量逐断言核验和人工抽查。
- **真实外部用户**。维护者题本、固定账号和合成样本无法推断外部用户成功率。需另取获授权的独立样本，记录任务分布、人工判定分歧与失败反馈。
