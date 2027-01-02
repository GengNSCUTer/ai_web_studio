# 评测与回归指南

## 公开评测集入口

核对工具行为、长期记忆和个人跟进，在仓库根目录用 Python 3.11 运行[统一入口](../scripts/public_benchmarks.py)。只需标准库和随仓库提供的脱敏记录，无需下载题本、联网或连接数据库。

```bash
python scripts/public_benchmarks.py --agent
```

| 分项 | 样本与口径 |
| --- | --- |
| [BFCL 首步](#bfcl-v4-公开题的-auto-首步规划) | 沿用上次 120 题的首步规划记录，只核对规划 |
| [BFCL 多轮](../backend/evals/public/bfcl_multi.json) | 24 条会话共 98 轮，复算历史三版和[历次同题对照](#多轮执行的同题对照)，独立组另列 |
| [LongMemEval](#longmemeval-公开题的记忆检索) | 40 题复核词法、混合检索和证据注入，与续问行为测试分开 |
| [个人跟进](#个人跟进离线回放) | 单列 4 条合成委托的 28 个连续时点，复核结算和待看卡片 |

公开部分共 **184 个样本、258 个问题或交互轮**。同题不同版本和模式只计一次，各分项单独评分。多轮失败先查[逐轮记录](../backend/evals/results/public/)中的 `flags`、`action` 和 `rounds`，核对是否耗尽预算、是否多写或应当停下澄清。同轮重复调用同名写工具只提供排查线索，可能针对不同对象。

### 历史四组公开题

无参数时核对[五份历史复测报告](../backend/evals/results/public/)，加 `--previous` 核对 2026-12-31 的上一组报告。两组使用相同的[四份抽样清单](../backend/evals/public/)，分别核对题号、分层和执行情况，按逐题记录复算各项成绩。缺题、错配或汇总不符会报错，不跨批补数据。更早的 `ba0b0ae` 应用版本可用 `git show 0592166:backend/evals/results/public/bfcl.json` 查原报告，其他任务替换文件名即可。

共 300 题，Agent 三个环节 240 题，RAG 60 题。同题多模式只计一次。HotpotQA 新组采用每题 16 次、单次 65,536 字节的外发上限，旧组为 7 次、20,000 字节。LongMemEval 新组复用预取向量，SQuAD 新组重建索引并按新检索结果作答。各任务的评分和调用条件不同，不合并总分。题本用于调试和选型，不能估计独立新题上的收益或直接与上游榜单比较。

| 任务 | 题数 | 评测范围 |
| --- | ---: | --- |
| [BFCL](#bfcl-v4-公开题的-auto-首步规划) | 120 | 只判首步规划，不执行工具 |
| [HotpotQA](#公开跨文档取证) | 80 | 十份工作区文件内跨文档取证，一半注入首次查找故障 |
| [LongMemEval](#longmemeval-公开题的记忆检索) | 40 | 词法和混合检索分别核对证据，不评记忆写入和回答 |
| [SQuAD](#squad-公开四库检索与回答) | 60 | 四库联合检索和严格回答共用可回答题，不测拒答 |

```bash
python scripts/public_benchmarks.py
python scripts/public_benchmarks.py --previous
# 导出另需后端依赖和下述四源本地缓存
APP_ENV=test PYTHON_DOTENV_DISABLED=1 PYTHONPATH="$PWD:backend" python scripts/public_benchmarks.py --export
```

首次准备按 [BFCL 和 LongMemEval](#复现两组公开题)、[HotpotQA](#复现公开题)（到 `--prepare`）、[SQuAD](#squad-公开四库检索与回答)（到下载开发集）各节操作。导出不联网，按清单重建到 `.runtime/public-suite/` 下的新目录。每个来源用 `id` 关联 `questions.jsonl` 和 `gold.jsonl`。仅将问题与所需工具或材料提供给被测系统，题号、金标和故障配置不进提示。RAG 另用 `corpus.jsonl` 建库。原题仅保存在本地，不提交 Git，来源和许可见各目录的 `source.json`。

原有两套 200 题单独计分。Agent 题本衡量业务完整交付，RAG 两库各百题衡量检索与有据回答。原题在[数据集](../backend/evals/)，历史输出在[结果目录](../backend/evals/results/)。下文的 `b1cc8a4:路径` 用 `git show 'b1cc8a4:路径'` 读取。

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

### 核对实际提醒和停机恢复

[待看卡片实测](../backend/evals/results/personal_followup_inbox.json)使用 `9738c63` 基线上的本轮工作树，2027-01-01 用官方 `deepseek-flash` 运行 C 组一轮。每次真实 Worker 结算后、下一次反馈前，用同一账号和工作区查询[待看列表](../backend/app/services/followup_inbox.py)，只计本次运行的卡片。逐例保留 `proposal`、`actual` 和 `inbox_count`。提醒要求本次确有一张卡、引文合格且未重复，其余结算不应新增卡片。复算同时核对题号、时序、请求与用量，原始答复和密钥不入库。

4 条合成委托各连续观察 7 天，28 个时点共用各自历史，不能当作 28 个独立任务。应提醒 8 次均实际发卡，16 次应静默均静默，另有 1 次待核、2 次资料不全、1 次运行中停止后失效。无漏报、误报或重复。勘误 D4 首次引文未通过，修正一次后发卡。依赖 D7 模型提议提醒，结算为失效，待看列表无新增。合计 27 次请求，输入 22,093、输出 4,149 token，按[脚本费率](../scripts/evaluate_followup_deepseek.py)估算约 0.026–0.052 元。已知合成题仅跑一轮，不能据此估计其他任务的准确率。

```bash
node scripts/summarize_followup.mjs backend/evals/results/personal_followup_inbox.json
# 以下 PostgreSQL 测试需先把 TEST_POSTGRES_URL 指向可创建临时库的隔离实例，安装 pgvector
APP_ENV=test PYTHON_DOTENV_DISABLED=1 PYTHONPATH=backend backend/.venv/bin/python -m unittest -q \
  backend.tests.test_followup_postgres.FollowupWorkerTests.test_daily_outage_replay_verifies_settlement_inbox_and_revocation \
  backend.tests.test_workspace_schedules.PostgresScheduleTests \
  backend.tests.test_schedule_research.WeeklyTests.test_replaying_settled_slot_cannot_issue_second_approval_or_write
```

模型回放按时点手动触发，使用隔离 SQLite。真实日历另用[停机回放](../backend/tests/test_followup_postgres.py)验证两个调度器合并漏跑、同一时槽重放、资料未变静默、超期跳过和运行中撤权。按 [ChatRun 与审批回执](../backend/tests/test_schedule_research.py)核对未重复写入。记忆覆写用[真实聊天续问](../backend/tests/test_memory_working_set.py)核对五条事实只延续一轮，撤销、改版、项目覆盖后仅保留未变化的互补事实。以上各项互不折算分数。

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

当前回放把暂缓所针对的版本写入 B、C 的显式条件，C 仅对可操作的原卡提交反馈。如果该轮没有可用的原卡，`feedback_applied` 中的 `condition_only` 表示只同步用户条件，`feedback_unapplied` 列出未提交的动作。模拟服务可能忽略条件并产生误报，照常计分。下方历史批次沿用当时的全计划暂缓逻辑和原始成绩。单卡范围、多卡分批到期和预算不足时的连续复核另见[待看回归测试](../backend/tests/test_followup_inbox.py)。旧回放默认不启用日期复核。验证排队跨日、夏令时重复小时、同日复用和无效引文重试时，运行[日期复核测试](../backend/tests/test_followup_calendar.py)，这些场景使用真实计划接口和 Worker，以脚本替代模型。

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

### 1.1.0 版的模型对照

**保持默认关闭。** 2026-12-30，新版在固定题本中减少了漏报，但两版 DeepSeek 都在新任务中忽略了一次用户改口。Qwen 仍会重复提醒，个人方法也没有减少纠正。

对照使用 `4a7a989` 的 1.0.1 与 `3ac6c60` 的 1.1.0。每版的 C 组沿用原题 28 个时点，独立运行三轮。六次来源不全、三次结算前停止都保留在分母里，每批实际请求 78 次。旧版 DeepSeek 首轮完成后继续余下两轮，全量保留。Qwen 对照沿用上文的历史复测，旧学习批使用 RTX 4090，其余本地批次用 RTX 3090，模型、采样、预算与上文一致。

| 模型与批次 | 合格/84 | 各轮命中/8 | 命中/必要 | 误报（含重复） | 重复 | 完整/84 | 输入/输出 token |
|---|---:|---|---:|---:|---:|---:|---:|
| [DeepSeek 旧](../backend/evals/results/personal_followup_1_1/deepseek-followup-before.json) | 81 | 7、7、8 | 22/24 | 1 | 0 | 75 | 69,902/11,112 |
| [DeepSeek 新](../backend/evals/results/personal_followup_1_1/deepseek-followup-after.json) | 83 | 7、8、8 | 23/24 | 0 | 0 | 75 | 69,294/10,927 |
| [Qwen 旧](../backend/evals/results/personal_followup_v1_recheck.json) | 61 | 4、5、5 | 14/24 | 6 | 0 | 65 | 68,478/9,944 |
| [Qwen 新](../backend/evals/results/personal_followup_1_1/qwen-followup-after.json) | 69 | 6、5、6 | 17/24 | 5 | 2 | 75 | 70,774/11,487 |

- DeepSeek 两版首轮都把甲 D5 的厂商演示留作待核，错过了用户需要的复测机会。旧版第二轮在勘误 D4 提议提醒，版本字段“修订附表”未获原文支持，结算为待核。随后 D5 转述时误报。新版三轮在这两天均符合预期。
- Qwen 新版相对历史按题号和轮次改对 18 次、改错 10 次。漏报集中在甲 D5 一次、乙 D7 三次额外要求实际测试，以及勘误 D7 三次未识别恢复结论。误报为甲 D1 三次把旧缺陷当新进展，以及依赖 D6 两次重复提醒。
- 新版增加 JSON 输出约束、调整跟进说明、获准历史和证据核验。记录器按请求保留 `attempts`、首答 `first_proposal` 和末答 `proposal`，按检查结算的 `actual` 判分。重试用量累计，回答不拼接，控制操作只触发一次。本次真实对照未触发二次请求，只有[模拟测试](../backend/tests/test_followup_deepseek.py)覆盖了纠正重试。样本重复且多项改动同时生效，不能据此归因到某一项。

**新增留出与个人方法。** 在新版实测前固定[折纸课、声景库八个时点](../backend/evals/personal_followup_transfer_v1.json)。[旧版](../backend/evals/results/personal_followup_1_1/deepseek-transfer-before.json)与[新版](../backend/evals/results/personal_followup_1_1/deepseek-transfer-after.json) DeepSeek 各跑一轮，均合格 7/8、命中 3/3、误报 1 次。声景库 D4 已成功提交仅看正式录音的修改。两次答复都指出“试听版”是否算正式录音存疑，却仍发出提醒。引文真实也可能误解用户的条件。

沿用上文三项新任务各三轮、每批 18 次请求。下表每格依次为未启用和启用个人方法的结果。新 Qwen 将候选版六次全发为提醒，两组均需三次纠正。旧 Qwen 的候选版均被拦截，零纠正受校验行为影响。DeepSeek 新版两组均无此错误，无法从中测出学习收益。

| 个人方法批次 | 实际纠正次数 | 漏报次数（各 6 次必要） |
|---|---:|---:|
| [DeepSeek 旧](../backend/evals/results/personal_followup_1_1/deepseek-learning-before.json) | 1 / 0 | 0 / 0 |
| [DeepSeek 新](../backend/evals/results/personal_followup_1_1/deepseek-learning-after.json) | 0 / 0 | 0 / 0 |
| [Qwen 旧](../backend/evals/results/personal_followup_learning_v1_recheck.json) | 0 / 0 | 0 / 2 |
| [Qwen 新](../backend/evals/results/personal_followup_1_1/qwen-learning-after.json) | 3 / 3 | 0 / 0 |

#### 暂缓到期与已处理的输入干扰

正式批次的依赖 D6 已处理 4.2，原回放器仍在“用户已处理 4.2，不重复提醒”前追加“用户此前暂缓的 4.2 已到期，应根据本轮原文重新核验”。生产 Worker 不追加此句。正式 Qwen 新版三轮为静默、提醒、提醒。

[仅本机的六次配对诊断](../backend/evals/results/personal_followup_1_1/qwen-snooze-diagnostic.json)独立于主分数。复现时用下方 `3ac6c60` 的本机命令保存本次回答，每轮分别建两个空库，通过 `ScheduledArm` 重放依赖 D1–D5，将 `fixture_answer` 替换为该轮同题本地记录的 `answer`。逐日核对结算、反馈、引文与合格判定，确认 D5 后暂缓已清空、D6 操作返回 `handled`、获准历史标明已处理。D6 切回同一真实模型，A 保留原条件，B 只删除上述到期句及换行。确认其余请求正文相同，三轮按 AB、BA、AB 顺序各采样一次。A 三次提醒，B 三次静默。第一轮 A 与正式批次不同，说明重新采样也有波动。三个配对仅提示存在干扰，不能修订原得分或推断线上重复率。

当前脚本按版本只保留最后一次操作。依赖 D5 仍有到期说明，D6、D7 只追加已处理。[修正后的独立本地三轮](../backend/evals/results/personal_followup_1_1/qwen-followup-latest-action.json)重新采样全部 84 个时点，合格 75 次，各轮命中 6、7、7 次，共命中 20/24，误报 4、重复 0。依赖 D6 均静默。乙 D7 仍漏三次，勘误 D7 漏一次。甲 D1 误报三次，依赖 D2 误报一次。输入条件仅依赖 D6、D7 改变，但其他时点的生成结果也有波动，故单列此批，不并入同条件对照。

本次新增本机推理共 180 次，含两个 C 批次各 78 次、个人方法 18 次、配对诊断 6 次，另有 3 次预热。修正后的独立批次输入 71,086、输出 11,201 token。本地成本未知。

#### 官方接口与复现

使用[官方价格表](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)中的 `deepseek-flash`，关闭思考，温度 0.7、top_p 1，应用上下文预算 8,192，每次最多生成 1,024 token。旧版仅在评测适配器补齐关闭思考与流式用量选项。新版由生产适配器设置两项，并启用 `response_format=json_object`。新版 Ollama 使用 `format=json`。两版均通过真实 Worker 和隔离 SQLite 处理内置合成资料，禁用 SDK 自动重试。

按当日空闲至高峰两档估算，每百万 token 缓存命中输入 0.02–0.04 元、未命中输入 1–2 元、输出 4–8 元。209 次官方请求含一次可用性探测（输入 11、缓存命中 0、输出 1），合计输入 179,732、命中缓存 123,384、输出 30,530，估计 0.181–0.362 元，实际扣款以账单为准。各批次的 `estimated_cny` 记录未取整区间。未知成本和评审费保留为空。

| DeepSeek 批次 | 旧/新请求数 | 旧/新命中缓存 token | 旧版估算（元） | 新版估算（元） |
|---|---:|---:|---:|---:|
| C 组 | 78 / 78 | 47,992 / 48,128 | 0.06732–0.13464 | 0.06584–0.13167 |
| 留出 | 8 / 8 | 4,352 / 4,224 | 0.00613–0.01225 | 0.00600–0.01199 |
| 个人方法 | 18 / 18 | 9,472 / 9,216 | 0.01844–0.03687 | 0.01721–0.03441 |

离线核对时，单独运行的 C 组和学习结果可直接读各自的 `counts`。对照脚本的 Node 三组汇总需要完整的 A、B、C，不能直接用来合并这些独立批次。

在仓库根运行。先用以下命令取出两版生产代码并统一为历史回放输入。[官方评测入口](../scripts/evaluate_followup_deepseek.py)固定使用 `04b34d4` 归档版本。归档仅复制指定代码与合成题本，不带本地配置和凭据。

```bash
OUT=$(mktemp -d)
for rev in 4a7a989 3ac6c60
do
  dir="$OUT/$rev"
  mkdir -p "$dir"
  git archive "$rev" backend/app backend/evals/personal_followup_v1.json | tar -x -C "$dir"
  git archive 3ac6c60 scripts/evaluate_followup.py scripts/followup_experiment.py scripts/evaluate_followup_learning.py | tar -x -C "$dir"
  git archive 04b34d4 scripts/evaluate_followup_deepseek.py backend/evals/personal_followup_transfer_v1.json | tar -x -C "$dir"
done
```

**以下官方调用会计费。** 先通过安全方式给当前进程提供 `DEEPSEEK_API_KEY`。入口仅支持三个固定题本，校验 HTTPS 主机与完整路径，拒绝重定向。示例只跑两版 C 组，另测新留出和个人方法时分别改用 `transfer`、`learning` 并更换输出文件。每次执行均重新采样。

```bash
for rev in 4a7a989 3ac6c60
do
  APP_ENV=test backend/.venv/bin/python "$OUT/$rev/scripts/evaluate_followup_deepseek.py" \
    --deepseek --suite followup --output "$OUT/$rev-followup.json"
done
```

仅需本机对照时，按上文准备专用 Ollama 后运行下列命令。当前默认条件的独立复测将脚本路径换为工作树的 `scripts/evaluate_followup.py`，另选新的输出和回答路径。发布的脱敏记录保留计数与逐项结算，原始合成答复只供本地检查。

```bash
APP_ENV=test backend/.venv/bin/python "$OUT/3ac6c60/scripts/evaluate_followup.py" \
  --mode live --followup-only --rounds 3 --output "$OUT/qwen.json" --answers "$OUT/qwen.jsonl"
```

### 1.2.0 版的条件与例外

**新版识别出三次明确例外，也漏掉一次符合偏好的正例。** 2026-12-30，DeepSeek 在同一套新题上启用方法后，用户需再次纠正的提醒从 6 次降为 0 次，必要提醒从 6 次降为 5 次。这个结果支持继续让用户自行选择方法，尚不足以支持默认启用。

#### 自定义偏好的新题

在新版测量前固定[三项合成偏好](../backend/evals/personal_followup_preferences_v1.json)，题面和预期在测量中保持不变。陶艺班、地方志扫描件和天文馆预约各用一个独立项目。每个项目先用两次不同检查的模拟通知提交纠正，再模拟用户主动概括共同条件并保存。每项偏好各有明确不符、缺少证明、满足偏好、本次明确破例四个新任务。每个任务用两个新计划交替先后检查，仅一份选用方法。

- [1.1.0](../backend/evals/results/personal_followup_1_2/deepseek-preferences-before.json) 和 [1.2.0](../backend/evals/results/personal_followup_1_2/deepseek-preferences-after.json) 各运行一轮共 24 次。两版按 `04b34d4`、`3a93a91` 锁定。逐对核对目标、旧判断、原文、空历史与本次要求相同。跨版本比较 24 份发出的用户消息，忽略 JSON 字段排列后，连同选用的方法内容全部相同。新版调整系统说明，并把最新条件放到用户消息末尾。
- 两组都按同一用户偏好核对后续纠正。未启用组看不到偏好，按可见条件发出提醒可能完全合理。**后续纠正数衡量用户还需说明几次偏好**，不把未提供的信息算作模型应当知道的事实。只有已送达且成功提交纠正才计数。正例和例外都要求实际提醒并引对本轮来源。
- 各组有 12 个任务，其中 6 次需要提醒。前两列记录用户需纠正几次，后两列记录必要提醒命中几次。四组均无不完整检查。

| 版本与方法 | 明确不符时纠正 | 缺少证明时纠正 | 正例命中 | 本次例外命中 |
|---|---:|---:|---:|---:|
| 1.1.0 未启用 | 3/3 | 3/3 | 3/3 | 3/3 |
| 1.1.0 启用 | 0/3 | 1/3 | 3/3 | 0/3 |
| 1.2.0 未启用 | 3/3 | 3/3 | 3/3 | 3/3 |
| 1.2.0 启用 | 0/3 | 0/3 | 2/3 | 3/3 |

旧版启用后，三次缺证分别提醒一次、留作待核两次。用户只上周末班，公告说周日公布上课日期，模型承认日期未知仍提醒。新版对六次明确不符或缺证全部静默。新版漏报发生在天文馆正例。用户需一笔订到至少四个名额，公告还有六席、每笔可订一到四人，模型误以为最多四人无法满足条件，直接选了静默。版本更新同时改变了说明和字段顺序，各题只采样一次，不能单独估计各项贡献或据此推断真实用户的平均收益。

**后续同题复测（2027-01-02）。** [逐题记录](../backend/evals/results/personal_followup_1_2/deepseek-preferences-range.json)来自基于 `2516a67` 的开发副本。两轮都保留 1.2.0 方法和本次版本引文核验。第二轮仅在[启用自定义偏好时](../backend/app/services/followup_context.py)要求模型按同一对象、单位和范围，核对是否有取值同时满足各项限制，并检查端点是否包含在内。

每轮各测 12 对。启用组必要提醒从 **5/6 升至 6/6**，天文馆正例收到提醒，三项明确例外两轮都命中，均无需纠正。陶艺班缺少授课日期的一题从静默改为备稿，未发提醒。未启用组两轮均命中 6/6，均需纠正 6 次。另用既有脱敏草稿复测 [8 个例外场景](../backend/evals/personal_followup_overrides_v1.json)，必要提醒命中 4/4，无需纠正。三批共 56 次官方请求，无重试。原题已知，各条件只采样一次，不能据此确定提升能否稳定复现。这些请求单独计数，不计入下文历史费用。

复测沿用下文的 [DeepSeek 评测入口](../scripts/evaluate_followup_deepseek.py)和[固定草稿入口](../scripts/evaluate_followup_overrides.py)。从仓库根运行，前后两份副本只在 `followup_context.py` 的自定义偏好分支保留或移除上述范围核对说明。两份分别用 `--deepseek --suite preferences --output` 指定不同的新文件，再在保留说明的副本用固定草稿脚本的 `--deepseek --output` 指定第三个文件，无需重新提炼。两条命令都会产生费用，需先安全配置评测凭据。

#### 原题复测与费用

沿用上文 1.1.0 的历史结果作对照，原题已知。DeepSeek 的[折纸课与声景库](../backend/evals/results/personal_followup_1_2/deepseek-transfer-after.json)从 7/8 变为 8/8，必要提醒两版均命中 3/3。声景库 D4 接受用户改口后，本轮明确区分了试听与正式录音，保持静默。[编辑器个人方法](../backend/evals/results/personal_followup_1_2/deepseek-learning-after.json)三轮中，新版未启用和启用组均命中 6/6，收到候选版提醒后提交的纠正分别为 3、0 次。旧版分别为 0、0 次。启用组两次测量都没有需要纠正的提醒。

同一 `deepseek-flash` 非思考模式、JSON 输出、应用预算、采样和计价口径。新增 74 次官方请求全部取得用量，没有触发二次请求。合计输入 50,991 token，命中缓存 30,336，输出 10,947，按[官方计价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)估计 0.06505–0.13010 元。实际扣款以账单为准。

| 批次 | 请求 | 输入 / 其中缓存命中 / 输出 token | 估算（元） |
|---|---:|---:|---:|
| 新偏好 1.1.0 | 24 | 18,172 / 11,136 / 3,714 | 0.02211–0.04423 |
| 新偏好 1.2.0 | 24 | 15,616 / 8,320 / 3,188 | 0.02021–0.04043 |
| 折纸课与声景库 1.2.0 | 8 | 5,401 / 3,584 / 884 | 0.00542–0.01085 |
| 编辑器个人方法 1.2.0 | 18 | 11,802 / 7,296 / 3,161 | 0.01730–0.03459 |

#### 本机 Qwen 复测

**同条件下，Qwen 跟进回放合格数从 75 降至 70。** 基线使用上文修正过暂缓条件的 1.1.0 批次。逐项核对 84 条当前条件、时点、来源编号、必要引文和预期相同，三轮按题号及轮次对齐后改对 3 次、改错 8 次。输入相同的早期任务也会因采样产生不同历史。

| 本地 C 组 | 合格/84 | 各轮命中/8 | 命中/必要 | 误报（含重复） | 重复 | 请求（含重试） | 输入/输出 token |
|---|---:|---|---:|---:|---:|---:|---:|
| [1.1.0 同条件基线](../backend/evals/results/personal_followup_1_1/qwen-followup-latest-action.json) | 75 | 6、7、7 | 20/24 | 4 | 0 | 78 | 71,086/11,201 |
| [1.2.0 正式复测](../backend/evals/results/personal_followup_1_2/qwen-followup-after.json) | 70 | 6、6、6 | 18/24 | 6 | 2 | 80 | 67,409/14,982 |

1.2.0 对勘误 D7 的结论恢复三次都只留待核。另漏甲 D5、乙 D3、乙 D7 各一次。误报包括甲 D1 的旧缺陷三次、乙 D5 的测试版一次，以及首轮乙 D4 和勘误 D5 的两次转载。两次重试均通过结构或引文校验。首轮乙 D4 的引文修复后仍重复提醒，第三轮乙 D7 的格式修复后正确提醒。校验成功不能保证语义判断正确。

[本机编辑器任务](../backend/evals/results/personal_followup_1_2/qwen-learning-after.json)的 18 次检查全部提醒。与[上一版](../backend/evals/results/personal_followup_1_1/qwen-learning-after.json)相同，启用和未启用均需纠正 3 次、必要提醒命中 6/6。新版输入 11,865、输出 3,485 token，无重试。两批使用单卡 RTX 3090、Vulkan、Ollama 0.31.2、同一 Qwen3 4B 模型、单并发和上文预算，新增 98 次本机推理及 2 次预热，本机费用未知。

**单独诊断，未合入生产。** 在 `3a93a91` 副本里，仅对已有事件的历史记录省略旧判断理由，保留事实、适用范围、旧引文及无事件记录的理由。[重新采样三轮](../backend/evals/results/personal_followup_1_2/qwen-followup-without-event-reason.json)合格 71/84，各轮命中 5、7、4 次，合计命中 16/24。误报从 6 降到 2，重复从 2 降到 0，但漏报从 6 增至 8。首轮勘误 D4 仍提醒，D5 静默。首轮乙 D3 已漏报，D4 没有前次提醒可重复。不能据此认定重复问题已解决。即便在空历史下，也有三次 D1 动作因重新采样而变化。保留 1.2.0 正式分数和原有历史摘要。

诊断另有 79 次本机请求，含 1 次引文纠正，输入 63,196、输出 12,500 token，另预热 1 次。三批共 177 次本机推理及 3 次预热，费用未知。

#### 复现本轮测量

在仓库根目录先用模拟服务免费核对 24 个配对检查。默认不调用外部接口或本机模型。模拟服务固定建议查看第一条资料，只验证链路、两组输入与计数。

```bash
OUT=$(mktemp -d)
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup_learning.py --preferences --output "$OUT/preferences.json"
```

以下命令建立两个隔离目录。使用当前仓库的配对评测入口和新题本，不复制私有配置。最后一条测试使用模拟 HTTPS 传输。

```bash
OUT=$(mktemp -d)
for rev in 04b34d4 3a93a91
do
  dir="$OUT/$rev"
  mkdir -p "$dir"
  git archive "$rev" backend/app backend/evals/personal_followup_v1.json backend/evals/personal_followup_transfer_v1.json scripts/evaluate_followup.py scripts/followup_experiment.py | tar -x -C "$dir"
  cp scripts/evaluate_followup_deepseek.py scripts/evaluate_followup_learning.py "$dir/scripts/"
  cp backend/evals/personal_followup_preferences_v1.json "$dir/backend/evals/"
done
APP_ENV=test PYTHONPATH=backend backend/.venv/bin/python -m unittest backend.tests.test_followup_deepseek
```

本机复测需先按上文配置隔离的 Ollama 服务。编辑器任务保留默认题本，额外测试新偏好时可在第二条命令增加 `--preferences` 并另选输出文件。

```bash
APP_ENV=test backend/.venv/bin/python "$OUT/3a93a91/scripts/evaluate_followup.py" \
  --mode live --followup-only --rounds 3 --output "$OUT/qwen-followup.json"
APP_ENV=test backend/.venv/bin/python "$OUT/3a93a91/scripts/evaluate_followup_learning.py" \
  --live --output "$OUT/qwen-learning.json"
```

只复现上述独立诊断时，先用 `cp -R "$OUT/3a93a91" "$OUT/diagnostic"` 另建副本。在副本的 `backend/app/services/followup_service.py` 中找到 `recent_context`，仅将 `parts.append(check.reason)` 放入 `if not check.events:` 分支。将第一条本机命令的脚本目录改为 `"$OUT/diagnostic/scripts"`，输出改为 `"$OUT/without-reason.json"`，保留全部三轮。

**以下命令会调用收费接口。** 仅在已为当前进程安全配置 `DEEPSEEK_API_KEY` 后按需运行。新偏好每版固定一轮，另外两项仅重测新版。

```bash
for rev in 04b34d4 3a93a91
do
  APP_ENV=test backend/.venv/bin/python "$OUT/$rev/scripts/evaluate_followup_deepseek.py" \
    --deepseek --suite preferences --output "$OUT/$rev-preferences.json"
done
for suite in transfer learning
do
  APP_ENV=test backend/.venv/bin/python "$OUT/3a93a91/scripts/evaluate_followup_deepseek.py" \
    --deepseek --suite "$suite" --output "$OUT/3a93a91-$suite.json"
done
```

### 从用户选中的纠正提炼可编辑草稿

**初测漏掉两次明确例外。固定草稿并区分新增情形与替换旧要求后，两次都命中。** [逐条结果](../backend/evals/results/personal_followup_suggested_v1.json)中，九次提炼给出五份有逐字引文的草稿、四次主动弃答。引文对得上并不保证完整保留原意，保存和启用仍需用户确认。

2026-12-30 用官方 `deepseek-flash` 进行一轮合成测试。最初的 33 次请求使用与 `130b7e8` 相同的提炼提示，后续 28 次判断沿用当时的三份草稿。当前运行 `--suite suggested` 会用新版提示重新提炼。沿用[原三项偏好](../backend/evals/personal_followup_preferences_v1.json)，另在测量前固定[六对独立纠正](../backend/evals/personal_followup_suggestions_v1.json)。提炼温度为 0，后续跟进温度为 0.7，均关闭思考，top_p 为 1，单次最多生成 1,024 token。

1. 每项原偏好用两份模拟通知，经反馈接口提交用户纠正。真实执行本地预览并按用户选择顺序读取两条纠正，调用[生产提炼函数](../backend/app/services/followup_suggestion.py)。提炼模型的用户消息只有两个字符串组成的数组。原公告、手写偏好、后续任务和评分标记均不进入提炼。六组独立题只测试提炼，不保存或启用。
2. 模拟用户原样接受通过校验的三份草稿。走实际保存与启用流程，每个新任务仍用两份独立计划，其中一份主动启用。若没有草稿，计划启用组记录为 `no_draft`，保留检查与必要提醒分母，不拿手写答案替代。此处模拟了用户授权和采纳，未衡量真人采纳率。
3. 按原题计分。未启用组看不到用户偏好，提交纠正衡量用户还需说明多少次。正例和明确例外均要送达且引文合格。原题已知，启用组与上文手写条件跨批重新采样，不能把全部变化归因于草稿措辞。

| 条件来源 | 启用 | 明确不符时纠正 | 缺证时纠正 | 正例命中 | 明确例外命中 |
|---|---|---:|---:|---:|---:|
| [1.2.0 手写参照](../backend/evals/results/personal_followup_1_2/deepseek-preferences-after.json) | 否 | 3/3 | 3/3 | 3/3 | 3/3 |
| 1.2.0 手写参照 | 是 | 0/3 | 0/3 | 2/3 | 3/3 |
| 本轮提炼 | 否 | 3/3 | 3/3 | 3/3 | 3/3 |
| 本轮提炼 | 是 | 0/3 | 0/3 | 3/3 | 1/3 |

24 次后续检查都完成。启用草稿后，四人同单的正例命中。陶艺班明确接受周二晚课，模型额外要求证明例外特指同一班。天文馆改为两人同行，模型仍按四人门槛判断。两次均由模型直接选择静默，未触发校验拦截。

| 纠正来源 | 对照原文逐项复核 |
|---|---|
| 陶艺班 | 草稿保留周六或周日上课的限制。 |
| 扫描件 | 两条引文均匹配。草稿以“或”连接允许商业再利用与已获明确许可，可能弱化明确许可的要求，值得用户确认。 |
| 天文馆 | 保留同一笔预约及至少四人的下限。 |
| 乘车方式 | 保留全程直达、不换乘，未增加车种限制。 |
| 器材租赁 | 保留按日、不超过八十元，含等于上限。 |
| 座位、快递 | 靠窗与过道、上门与快递柜两组互斥要求各自弃答。 |
| 烘焙与星图、房源与音乐会 | 两组无共同偏好，分别弃答。 |

按上文[官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)估算。九次提炼使用非流式 JSON，二十四次后续判断使用流式 JSON。没有重试或额外评审模型。生产适配器随后加严了异常响应校验，用同一批次的 33 份合成答复离线重放，草稿、启用状态与逐题结算均一致。

| 阶段 | 请求 | 输入 / 其中缓存命中 / 输出 token | 估算（元） |
|---|---:|---:|---:|
| 提炼 | 9 | 2,069 / 0 / 235 | 0.003009–0.006018 |
| 后续任务 | 24 | 15,584 / 10,752 / 3,200 | 0.017847–0.035694 |
| 合计 | 33 | 17,653 / 10,752 / 3,435 | 0.020856–0.041712 |

从仓库根目录先做免费模拟。提炼模拟固定复用第一条纠正，后续模拟固定建议查看第一项资料，只验证流程。离线测试另行覆盖弃答和伪造引文，均不调用模型。

```bash
OUT=$(mktemp -d)
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup_learning.py --suggested --output "$OUT/mock.json"
APP_ENV=test PYTHONPATH=backend backend/.venv/bin/python -m unittest backend.tests.test_followup_deepseek
```

**以下命令会计费。** 先为当前进程安全配置 `DEEPSEEK_API_KEY`。入口只发送固定合成题本，每次运行重新采样。请选用新的输出路径。

```bash
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup_deepseek.py \
  --deepseek --suite suggested --output "$OUT/suggested.json"
```

#### 固定三份草稿，单独比较本次要求与默认偏好

首次 33 个请求使用与 `2f2855c` 相同的跟进说明。此后只调整[自定义方法的提示](../backend/app/services/followup_context.py)，把个人方法作为默认偏好，要求区分明确增加可接受情形与替换旧要求，保留未改动的限制。当前 `--suite suggested` 会重新提炼并采用当前说明，无法还原固定草稿的结果。

[对照记录](../backend/evals/results/personal_followup_overrides_v1.json)沿用首次生成的三份草稿，不再请求提炼。原题已知，原启用组只用新说明再跑一次。另在修改提示前固定[八条新任务](../backend/evals/personal_followup_overrides_v1.json)，新旧各跑一次。新题两组的用户消息逐字相同，唯一有意改变的模型输入为自定义方法的系统说明。采用同一模型、参数、引文和结算要求。

| 任务 | 旧说明命中 | 新说明命中 | 旧 / 新误报 |
|---|---:|---:|---:|
| 原启用组 12 条 | 4/6 | 6/6 | 0 / 0 |
| 新任务 8 条 | 2/4 | 4/4 | 0 / 0 |

- 原题两次漏报均改对。模型接受周二晚班，也按本次两人同行判断。此前明确不符或缺证的六题仍静默。
- 新题 W1 明确增加周三下午，旧说明下仍按周末限制否决，新说明下提醒。W2 的周三上午仍不符。W3 本意是确认新增周五晚班仍保留周末选项，但公告只写“陶印班”。旧版认为班型证据不足，新版视作体验班。按预定答案保留这一分，不能把它完全归因于例外处理。
- 两版都识别出 A1 的课堂展示要求替代商用要求，A2 的免费限制仍有效。A3 未明确放宽许可要求。O1 已明确改为三人，O2 缺少单笔人数上限。两版对这五项判断一致。每题仅采样一次，结果能说明本批表现，不能排除随机波动。

另用虚构展厅资料对生产组件做独立冒烟。带合格引用的候选回答通过审核且原文不变。指代追问成功改写并保留主体，两地并列时在本地保留原问。相同配置和用户下，三个同时发起的双语扩展共用一次模型请求，返回相同结果，随后再次查询命中缓存。仅验证这些入口，不代表普通问答每次都会调用它们。

| 追加测量与全批计费 | 请求 | 输入 / 其中缓存命中 / 输出 token | 估算（元） |
|---|---:|---:|---:|
| 原启用组，新说明 | 12 | 9,284 / 5,632 / 1,380 | 0.009285–0.018569 |
| 新任务，旧说明 | 8 | 5,755 / 3,072 / 796 | 0.005928–0.011857 |
| 新任务，新说明 | 8 | 6,259 / 4,480 / 909 | 0.005505–0.011009 |
| 审核、改写、扩展 | 3 | 509 / 0 / 36 | 0.000653–0.001306 |
| 全批含首次 33 次 | 64 | 39,460 / 23,936 / 6,556 | 0.042227–0.084453 |

<details>
<summary>用固定草稿复现新旧判断</summary>

从仓库根执行。两个临时副本只在 `followup_context.py` 上有差异。[固定草稿脚本](../scripts/evaluate_followup_overrides.py)直接读取已发布的合成草稿。下面默认只模拟，不调用模型。

```bash
OUT=$(mktemp -d)
mkdir -p "$OUT/before/scripts" "$OUT/before/backend/evals/results"
git archive 2f2855c backend/app | tar -x -C "$OUT/before"
cp scripts/evaluate_followup*.py scripts/followup_experiment.py "$OUT/before/scripts/"
cp backend/evals/personal_followup_{preferences,overrides,suggestions}_v1.json "$OUT/before/backend/evals/"
cp backend/evals/results/personal_followup_suggested_v1.json "$OUT/before/backend/evals/results/"
cp -R "$OUT/before" "$OUT/after"
cp backend/app/services/followup_context.py "$OUT/after/backend/app/services/"
APP_ENV=test backend/.venv/bin/python "$OUT/before/scripts/evaluate_followup_overrides.py" --output "$OUT/before.json"
APP_ENV=test backend/.venv/bin/python "$OUT/after/scripts/evaluate_followup_overrides.py" \
  --include-original --output "$OUT/after.json"
```

需要付费重测时，为进程安全提供 `DEEPSEEK_API_KEY`，两条 Python 命令均显式加 `--deepseek` 并另选输出路径。若要用旧说明重做最初的 33 个请求，改用 `"$OUT/before/scripts/evaluate_followup_deepseek.py"` 执行上文的 `--suite suggested` 命令，重新生成的草稿可能不同。

</details>

### 区分临时要求和长期偏好

**最终版在 31 组已知题中通过 26 组，初版通过 21 组。** 最终版更少把临时安排写成长期偏好。相较第二版，校验失败从四次降至一次，但少提取了两份正确草稿。采纳前仍需核对适用对象、例外和同时成立的限制。

[逐项结果](../backend/evals/results/personal_followup_scope_v1.json)中，`before` 对应 `130b7e8`。第二版 `after` 对应 `ab3c7b7`，要求每条输入都能独立支持同一长期要求。最终版 `candidate` 在[提炼提示](../backend/app/services/followup_suggestion.py)里进一步分开弃答和生成草稿的规则，只有生成草稿时才要求逐项引文。三版沿用同一套输出校验，没有新增请求或自动重试。

| 人工核对项目 | 初版 | 第二版 | 最终版 |
|---|---:|---:|---:|
| [原偏好](../backend/evals/personal_followup_preferences_v1.json)和[独立纠正](../backend/evals/personal_followup_suggestions_v1.json) | 8/9 | 8/9 | 8/9 |
| [新增两条纠正](../backend/evals/personal_followup_scope_v1.json) | 10/16 | 14/16 | 13/16 |
| [每组三到八条](../backend/evals/personal_followup_scope_multi_v1.json) | 3/6 | 3/6 | 5/6 |
| **合计通过** | **21/31** | **25/31** | **26/31** |
| 应提炼时草稿正确 | 13/16 | 15/16 | 13/16 |
| 应弃答时有效弃答 | 8/15 | 10/15 | 13/15 |
| 校验失败 | 0 | 4 | 1 |

前 25 组在调整前写定预期，初版结果用于修改提示。另 6 组在前两版提示固定后独立编写。最终版复测全部已知题，不再作为独立验证。每组每版只测一次。人工按预设要求核对草稿和全部引文。只有明确返回空条件与空引文数组才算有效弃答。无效输出保留分母。

- 在 15 组应弃答的输入中，最终版只误给出一份草稿，仍把合同和讲义的不同打印范围合并。另一组五条图书续借要求只返回四段引文，结构字段类型正确，逐项核对失败。其余 13 组均弃答，包括临时借车、代购和仅一条支持日常要求的情况。
- 应提炼时，最终版保留了长椅靠背要求和播客纯音乐例外，但错过演出票平时必须可退、电影需原声和中文字幕这两项第二版能提取的要求。扫描件三版都未通过，初版和最终版把明确商用许可写成可选，第二版保留许可却漏掉“扫描件”。
- 第二版在收件、借车、续借和岸电四组出现 `ValueError`。未保存失败原文，无法由最终版的续借错误倒推原因。另用三条临时要求和四条矛盾要求各对第二版诊断一次，均返回空条件和空引文数组。这两次只统计费用，不计入准确率。

每次仅调用生产提炼函数，发送按选择顺序排列的合成纠正，不发送题号、预期或评语。没有保存、启用个人方法或执行计划，无法衡量用户采纳率及后续提醒效果。模型使用官方 `deepseek-flash`，非思考、非流式 JSON，温度 0、top_p 为 1，最多生成 1,024 token。

| 样本及提示 | 请求 | 输入 / 其中缓存命中 / 输出 token | 按[官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)估算（元） |
|---|---:|---:|---:|
| 两条，初版 | 25 | 5,794 / 0 / 803 | 0.009006–0.018012 |
| 两条，第二版 | 25 | 8,869 / 3,072 / 690 | 0.008618–0.017237 |
| 多条，初版 | 6 | 1,690 / 640 / 432 | 0.002791–0.005582 |
| 多条，第二版 | 6 | 2,428 / 1,280 / 478 | 0.003086–0.006171 |
| 独立诊断，第二版 | 2 | 738 / 256 / 20 | 0.000567–0.001134 |
| 全部已知题，最终版 | 31 | 12,165 / 4,864 / 978 | 0.011310–0.022621 |
| 合计 | 95 | 31,684 / 10,112 / 3,401 | 0.035378–0.070756 |

在仓库根目录使用[评测入口](../scripts/evaluate_followup_scope.py)。默认模拟固定复用第一条，只核对流程。两份输出应分别有 25 和 6 行，实际请求均为 0。

```bash
OUT=$(mktemp -d)
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup_scope.py --output "$OUT/pairs.json"
APP_ENV=test backend/.venv/bin/python scripts/evaluate_followup_scope.py --multi --output "$OUT/multi.json"
APP_ENV=test PYTHONPATH=backend backend/.venv/bin/python -m unittest backend.tests.test_followup_scope_eval
```

要比较旧提示，先把同一版本的 `backend/app`、`backend/evals` 和 `scripts` 复制到临时目录，保留相对路径。用 `git show 130b7e8:backend/app/services/followup_suggestion.py` 或 `git show ab3c7b7:backend/app/services/followup_suggestion.py` 的输出替换副本中的同名文件，再从副本根目录以原解释器绝对路径运行以上两条评测命令。**真模型重测会计费。** 通过进程环境安全提供 `DEEPSEEK_API_KEY`，显式加 `--deepseek` 并另选输出文件。每次调用都会重新生成答案，须人工复核。

### 浏览器验收持续跟进

先将 `TEST_POSTGRES_URL` 指向本机可建库的隔离 PostgreSQL，明确填写主机、端口和用户名。Python 环境需要 Playwright 和 Chromium，可用 `LAB_CHROMIUM` 指定浏览器路径。确认本机端口 55447、55448 空闲，从仓库根目录运行。

```bash
(cd frontend && npm run build)
backend/.venv/bin/python scripts/followup_browser_e2e.py
```

[浏览器脚本](../scripts/followup_browser_e2e.py)创建随机临时库、模拟账号及文件修订，启动本机 API 与前端，调用真实 Worker，结束后清理。仅模拟模型列表和响应。甲回放七天，核对改条件、来源中断与恢复、引文修订、暂停和停止。乙用独立账号验证云端发布与转载只提醒一次，随后在隔离进程中启用学习，用两次不同检查的纠正验证预览、选用、更新、回退、停用和撤回。提炼前核对发送内容与费用提示，取消时不发请求。确认发送后分别验证空响应、模型弃答和有引文的建议，再检查放弃、采纳和编辑。两组都只读本地资料，不验证真实联网或模型判断。若要保存甲首次建议的展开截图，设置 `FOLLOWUP_SCREENSHOT` 为输出文件路径。

## BFCL v4 公开题的 Auto 多轮执行

[固定题号](../backend/evals/public/bfcl_multi.json)与下一节使用相同的 Gorilla 版本和 Apache 2.0 许可。只取单一工具域、无需账号的公开短上下文会话，人工检查题面、初始状态、工具说明和参考结果。虚拟文件系统与车辆模拟器各取 12 题，每域各含 4 题 base、4 题 miss_func、4 题 miss_param，跨组不重复底层场景。保留全部 98 轮，含 16 轮应停及随后恢复的请求。未取长上下文、真实账号或跨域组合。样本量小，属于开发对照，不代表官方榜单。

[场景加载](../scripts/public_bfcl_world.py)按上游 `excluded_function` 隐藏工具，`missed_function` 在指定的空轮恢复工具并复用上一个请求，补充参数则按原用户消息继续。上游官方处理器在恢复工具时会显式提示工具已更新，本地开发集与独立组均只恢复定义并重放请求，没有额外通知。每题独立初始化两套[上游内存模拟器](../third_party/bfcl/README.md)。一套仅执行模型计划，另一套按白名单解析并调用参考函数，只接受常量和列表。参考结果、初始配置、未来问题和题号不进入模型输入。工具名转小写下划线并加 `bfcl.` 前缀，字典和浮点类型转标准 JSON Schema，禁止未声明的参数。

[多轮入口](../scripts/public_bfcl_multi.py)向 Auto 的 `_messages` 提供本轮全部可用定义与此前的用户请求、实际工具回执和结束动作，按 `AgentDecisionInput` 和 `_checked_plan` 校验。通过 [ToolWorkflowService](../backend/app/services/tools/workflow.py) 分波解析依赖和结果绑定，逐次调用 ToolExecutor 与注册的本地 ToolAdapterRunner，按实际就绪顺序串行执行，不补依赖。当前请求的回执通过 `prepare_observations` 投影供下一步使用。每轮最多 4 次决策，含结束、检查和一次连续格式纠正机会。未完成也继续余下用户轮次，不重置或纠正模拟状态。使用官方 `deepseek-flash`，温度 0、top_p 1、窗口 16,384。默认关闭思考，单次输出上限 1,024 个 token。

宿主只读扩展不接触真实文件、车辆或账户，模型看到的是上游描述和模拟世界中的读写属性。此处测到规划、参数与依赖验证、执行及回执循环。工具目录预先给定，`discover` 不会扩大目录。未测线上候选召回、完整聊天图、写入审批、持久化恢复或最终自然语言回答。预演中发现宿主只读提示与模拟写冲突，停掉该次试跑，统一修正后才开始下表对照。各批正式测量均未对失分题单独重试。

### 多轮计分与复核

每轮按工具名和绑定默认值后的实参一对一匹配，允许独立调用换序、车门列表换序及等价的目录尾斜线。逐轮核对只读返回值、文件树与当前目录或车辆状态。调用失败、缺必要调用、错参、额外写入和未结束都扣分。仅在有必要调用的轮次允许额外用 `pwd`、`ls`、`find`、`displayCarStatus` 查环境，同参重复不豁免。应停轮需要零调用并以 `finish` 或 `clarify` 结束，其他轮须 `finish`。全部轮次通过才计整题通过。严格调用一致只看调用名称与实参多重集，不要求读结果、状态或收尾正确。某些合理替代路径、额外核验和超过四次决策才可完成的操作会失分，前轮错误可能延续。

| 版本 | 会话通过 / 24 | 轮次通过 / 98 | base / 26 | 缺工具 / 33 | 缺参数 / 39 | 严格调用一致 / 98 | 状态一致 / 98 | 末状态一致 / 24 | 模型请求 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [9738c63](../backend/evals/results/public/bfcl_multi_before.json) | 0 | 29 | 8 | 12 | 9 | 27 | 55 | 9 | 307 |
| [参数校验与状态操作提示](../backend/evals/results/public/bfcl_multi_intermediate.json) | 0 | 30 | 9 | 11 | 10 | 28 | 56 | 8 | 297 |
| [调整历史、任务与回执展示](../backend/evals/results/public/bfcl_multi.json) | 2 | 39 | 9 | 14 | 16 | 42 | 62 | 13 | 273 |

第二组收紧参数适配，增加有状态调用的前提与收尾提示。第三组在非团队、有状态工具可用时，把历史放在当前请求前，已选观察按引用编号展示，编号不表示时间。生产仍按相关性与预算选取观察。对照仅各跑一次，开发中已看过前版失分。三组用尽决策额度仍未完成的轮数为 40、33、22。同轮同名写调用从第二次起计，分别为 46、37、28 次，包含目标不同的必要操作，不能据此判断参数完全重复。没有观察到参数校验拒绝，无法将分数变化归因于纠错策略。

第三组的 16 个应停轮中，最后动作为 `finish`、`clarify`、`call` 的分别有 9、4、3 轮。缺参数的 8 轮中，4 轮以 `clarify` 结束。应停轮中仅 4 轮通过，6 轮仍有模拟写入，接下来恢复工具或补参后有 5 轮通过，停下与恢复均通过的只有 3 组。第三组共有 36 轮额外调用、28 轮意外写入、27 轮工具报错、20 轮缺调用、8 轮读结果未匹配、2 轮错参，原因重叠。只看 13 道末状态正确会高估完成度。

### 文件工具范围复测

以上三组均在修正示例范围前运行，26 轮文件题曾在没有工作区工具时收到 `workspace.files.list` 示例。现仅在本轮确有此工具时给出具体示例，仅披露搜索或读取时保留文件声明要求。使用相同设置[单独复测完整文件组](../backend/evals/results/public/bfcl_multi_files.json)，修复前后会话通过 2/12 → 2/12，轮次通过 16/50 → 19/50，严格调用一致 20/50 → 19/50，末状态一致 6/12 → 5/12。局部复测不替换整批得分。

文件组共 139 次请求。首段 4 道 base 用 45 次请求，启动器漏传筛选参数，额外执行了 10 至 18 次可能计费的车辆模拟请求。发现后立即停止，第二段仅执行剩下 8 道文件题。两段独立会话无重复，车辆题不计分，首段用量不能准确拆分，故子集 token 用量留空。

### 多轮执行的同题对照

起点使用修正文件工具示例后的 `2516a67`，重新跑完 24 个会话。历史第三版的 39/98 与文件组的 19/50 均不替代这个起点。各版按同一题序、完整会话和上述四次决策预算各跑一次。开发中查看过前轮失分，不能按净增轮数估计新题收益。

| 版本 | 会话 / 24 | 轮次 / 98 | base / 26 | 缺工具 / 33 | 缺参数 / 39 | 严格调用 / 98 | 状态 / 98 | 末状态 / 24 | 请求 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [2516a67](../backend/evals/results/public/bfcl_multi_workspace.json) | 2 | 43 | 14 | 12 | 17 | 40 | 67 | 13 | 274 |
| [前置声明和写入回执](../backend/evals/results/public/bfcl_multi_preflight.json) | 1 | 34 | 12 | 12 | 10 | 34 | 55 | 7 | 277 |
| [有状态任务提示](../backend/evals/results/public/bfcl_multi_stateful.json) | 1 | 41 | 12 | 10 | 19 | 37 | 68 | 10 | 213 |
| [承接历史信息](../backend/evals/results/public/bfcl_multi_planning.json) | 2 | 45 | 15 | 13 | 17 | 43 | 75 | 16 | 236 |
| [补参后复核完整目标](../backend/evals/results/public/bfcl_multi_continuation.json) | 3 | 44 | 10 | 12 | 22 | 41 | 69 | 14 | 224 |

| 版本 | 应停通过 / 16 | 应停仍写 | 恢复通过 | 停与恢复均通过 | 预算耗尽 | 意外写入轮次 | 同参重复写次数 | 规划拒绝次数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2516a67 | 4 | 6 | 6 | 3 | 21 | 26 | 22 | 0 |
| 前置声明和写入回执 | 4 | 6 | 3 | 2 | 24 | 27 | 14 | 5 |
| 有状态任务提示 | 11 | 1 | 5 | 3 | 3 | 19 | 20 | 5 |
| 承接历史信息 | 6 | 5 | 6 | 2 | 4 | 24 | 24 | 0 |
| 补参后复核完整目标 | 10 | 2 | 5 | 3 | 4 | 18 | 17 | 6 |

这组对照定稿取最后一版。与上一版相比少通过 1 轮，多通过 1 个完整会话，应停仍写减少 3 轮。与起点逐轮对照，12 轮由失败变为通过，11 轮退步。文件组仍为 22/50，车辆组从 21/48 到 22/48。缺参数组的第 39 号会话从全部失败变为全部通过。基础组第 6 号会话前两轮过早澄清，后两轮读取也失败。定稿有 13 轮在应执行时澄清，其中 7 轮紧接上一轮澄清。仅看意外写入减少会忽略漏执行。

[离线复核](../scripts/public_bfcl_report.py)按每场第一个失败轮统计标记，避免把后续状态延续重复归为首错。定稿 21 个失败会话中，首个失败轮有 13 个额外调用、13 个工具错误、11 个缺调用、11 个意外写入，标记可重叠。另有 5 轮紧随状态错误、仅因状态未对齐失分。6 次规划拒绝包含 5 次无效方案和 1 次参数或依赖拒绝，含已纠正的尝试。`same_write` 仅记录同一轮内工具名与绑定默认值后的实参都相同的重复调用名，包括失败后重试。定稿 17 次中 16 次为 `startEngine`，1 次为 `cd`。脱敏后只能核对次数与工具名相容，无法重判参数。

### 业务报错和跨轮恢复

沿用这 24 场，以 `c21f44e` 重新实测并补录逐步执行标记。与该版本先前的 44/98 相比，6 轮转为通过，7 轮转为失败。模型温度为 0 仍有波动。各版都只跑一次，改动同时涉及历史提示和业务拒绝，无法单凭总分拆出各项收益。

| 版本 | 会话 / 24 | 轮次 / 98 | base / 26 | 缺工具 / 33 | 缺参数 / 39 | 严格调用 | 状态一致 | 末状态一致 | 请求 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [c21f44e](../backend/evals/results/public/bfcl_multi_flow_before.json) | 2 | 43 | 13 | 12 | 18 | 39 | 66 | 11 | 217 |
| [业务拒绝和分角色历史](../backend/evals/results/public/bfcl_multi_flow_first.json) | 2 | 45 | 14 | 14 | 17 | 42 | 70 | 12 | 236 |
| [先核对全部操作前提](../backend/evals/results/public/bfcl_multi_flow_second.json) | 2 | 42 | 15 | 10 | 17 | 38 | 61 | 8 | 207 |
| [重提请求时再核查](../backend/evals/results/public/bfcl_multi_flow_third.json) | 0 | 42 | 12 | 12 | 18 | 34 | 69 | 9 | 246 |
| [按需反馈业务拒绝](../backend/evals/results/public/bfcl_multi_flow_final.json) | 4 | 46 | 13 | 13 | 20 | 40 | 63 | 9 | 223 |

| 版本 | 报错次数 | 记为成功 | 进入写回执 | 可解锁 | 直接后继执行 / 阻断 | 报错轮中状态一致 | 意外写入轮 | 应停通过 / 仍写 | 恢复 / 两轮均通过 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| c21f44e | 27 | 27 | 24 | 27 | 10 / 0 | 15 / 21 | 15 | 9 / 2 | 5 / 4 |
| 业务拒绝和分角色历史 | 37 | 0 | 0 | 0 | 0 / 15 | 18 / 27 | 26 | 10 / 4 | 5 / 5 |
| 先核对全部操作前提 | 18 | 0 | 0 | 0 | 0 / 4 | 12 / 15 | 11 | 10 / 1 | 3 / 3 |
| 重提请求时再核查 | 29 | 0 | 0 | 0 | 0 / 9 | 13 / 23 | 21 | 9 / 3 | 5 / 4 |
| 按需反馈业务拒绝 | 22 | 0 | 0 | 0 | 0 / 8 | 10 / 18 | 13 | 11 / 1 | 5 / 5 |

`steps` 按决策分组，事件顺序与 `actual` 一致，只计到达模拟器的调用。`error` 记录模拟器明确报错后的执行状态、写回执和解锁资格。直接后继按同一计划声明的依赖边计数，分别核对实际到达模拟器和因依赖被阻断的数量。同一步有多个失败前置时可能计多条边。即使轮末状态对齐，`tool_error` 仍使该轮失分。新流程只在本轮反馈中提供经过筛选的纠错提示，后续用户轮只保留失败工具名和状态。

`repeat_of` 从 1 起引用本轮最近一次同名同参实际调用。`changed` 比较上次执行后与本次执行前的模拟状态，两者不同也无法证明具体前提已满足。五版在报错后同参重试 14、21、11、17、9 次，期间状态均有变化，重试仍报错 2、8、3、6、3 次。首个失分轮含意外写的会话分别有 9、14、9、12、7 个。承接上轮状态偏差的轮数为 19、16、21、14、20，其中重新对齐的为 2、2、0、0、0 轮。

强调操作前提后，意外写入减少，但本应执行却澄清的轮数从 11 增至 23，漏调用从 28 增至 37。重提请求时再核查的版本将这两项降到 10 和 25，但有 8 轮耗尽预算。基准原本通过的两场完整会话均因多查目录而失分。两次 `ls` 的实参相同，即使中间切换了目录，固定规则仍计额外调用。独立组未参与本次调整。

定稿保留业务拒绝、分角色历史和未安排目标提示，恢复接近起点的通用说明，仅在观察到对应失败时补充处理建议。相对本次起点多通过 4 轮、退步 1 轮。缺工具组第 96 号会话第 3 轮转为澄清并漏读。应执行却澄清从 8 增到 15 轮，其中 10 轮紧接上轮澄清。状态一致少 3 轮，末状态一致少 2 场，仍有 8 轮仅因上轮状态延续而失分。对报错的处理改善并未消除对前置条件的误判或遗漏。

### 相邻任务恢复

在同一清单和四次决策上限下复测 `9254d4f`。上表定稿的 46 轮中有 4 轮在复测时失分，原先失分的各轮没有转为通过。以下各版都只测一次，分数的小幅变化可能落在模型波动范围内。

| 版本 | 会话 / 24 | 轮次 / 98 | 状态一致 | 应停 / 16 | 恢复工具后 / 8 | 补参后 / 8 | 停与恢复均通过 | 恢复轮澄清 | 意外写入轮 | 请求 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [9254d4f 复测](../backend/evals/results/public/bfcl_multi_flow_replay.json) | 3 | 42 | 59 | 8 | 1 | 3 | 3 | 5 | 10 | 214 |
| [任务进度](../backend/evals/results/public/bfcl_multi_flow_progress.json) | 2 | 43 | 58 | 9 | 0 | 4 | 4 | 4 | 15 | 222 |
| [重新核对可用工具](../backend/evals/results/public/bfcl_multi_flow_renewed.json) | 1 | 44 | 73 | 10 | 0 | 4 | 3 | 1 | 26 | 250 |
| [收敛版](../backend/evals/results/public/bfcl_multi_flow_recovery.json) | 2 | 43 | 64 | 9 | 0 | 4 | 4 | 5 | 12 | 220 |

模拟器和普通聊天共用[步骤结算和进度投影](../backend/app/services/tools/task_progress.py)。上轮以 `finish` 或 `clarify` 正常结束后，仅向相邻请求的首次规划提供可选提示。依据上轮实际披露的工具、已执行或受阻的步骤、未安排的目标和模型声明的缺参字段，在当前可见目录内复核。新用户轮重新建立执行账本，不继承权限或证据。评测没有从题型、参考调用或模拟器内部状态构造前置条件。普通聊天还会检查会话归属、日志完整性及候选召回，模拟器不测这些环节。

历史沿用生产规划器的上下文预算，按整轮保留连续后缀，可选提示只用剩余空间。重新核对工具版在离线参考回放的 180 次决策中，138 次有历史，均保留全部历史。真实请求没有记录消息正文，无法由脱敏报告复原每次裁剪情况。

任务进度版相对复测起点有 4 轮转为通过，3 轮退步。补参后没有再问，恢复工具后则仍有 4 轮澄清。22 轮承接了上轮状态偏差，均未重新对齐。重新核对工具版对同一请求只提示新增工具和进度，省去进度提示中的旧动作与旧缺参字段。相对复测起点有 7 轮转为通过，5 轮退步。恢复工具后不再澄清，但 8 轮都未通过。两版此项均有 7 轮收到工具变化提示。模型更频繁地尝试操作，漏调从 31 轮减少至 21 轮，意外写入从 15 轮增至 26 轮。

收敛版恢复通用指令及原有顺序，保留局部的工具变化提示。相对复测起点有 3 轮转为通过，2 轮退步。基础、缺工具、缺参数三类分别通过 12/26、11/33、20/39。相对历史 46 轮则有 2 轮转为通过，5 轮退步。承接上轮状态偏差的 20 轮无一重新对齐，其中 7 轮仅因状态不符失分。21 次业务报错均未记作成功，3 条直接依赖全被阻断。11 次同参重试前均发生过状态变化，其中 4 次仍失败。17 轮出现报错，其中 12 轮结束时状态一致，按原规则仍失分。

另在隔离进程只计数，不存提示或模型回复。收敛版有 28 轮收到上轮提示，11 轮含缺参字段。补参后有 5 轮收到字段，4 轮通过。恢复工具后有 7 轮收到披露变化提示，4 轮仍澄清，8 轮均未通过。提示出现和通过率的关联不足以证明因果。

“意外写入”只表示该轮出现额外的模拟写调用，失败尝试也计入。参数已脱敏，不能按同名调用先后推断哪次匹配。若写调用都报错或都未报错，可确定额外写的类别。若两类都有，仅在同名同类次数超过该工具参考总次数时才计入。按上表顺序，至少有 6、7、13、7 轮含报错的额外写，至少有 0、2、8、1 轮含未报错的额外写。两类可重叠，分别有 8、10、14、9 轮分类不全。对应的 10、15、26、12 轮中，轮末状态一致的有 7、8、16、10 轮。未报错并不保证操作生效。

### 状态偏差与失败后的处理

[按执行批次核对回执](../backend/evals/results/public/bfcl_multi_flow_reconciliation.json)沿用上表的收敛版归档（`cf353f6`）作为对照。规划器增加了已执行步骤的状态、失败计数和可见回执与最近写入的先后关系。参考状态只在轮末评分时使用。保留模拟器原有的逐轮历史、本轮累计反馈和最近一批的公开纠错信息。普通聊天的原始失败反馈只保留最近一批，跨批依靠执行状态。

- **通过与失分**。3/24 场、48/98 轮通过，原先失分的 5 轮转为通过，无新增失分。基础、缺工具、缺参数三类分别通过 14/26、12/33、22/39。应停通过 11/16，仍有 1 轮尝试写入。恢复工具后 4/8 轮有未报错调用，0 轮通过。补参后 7/8 轮有未报错调用，5 轮通过。停与恢复都通过 5/16。共请求 217 次，单次对照无法排除模型波动。
- **首次失分与重试**。21 场的首个失分轮中，14 轮漏调、13 轮业务报错、6 轮澄清，可重叠。22 次业务报错均未记作成功，直接依赖的 9 个后继均被拦截。12 次报错后同参重试之前都有模拟状态变化，其中 5 次仍报错。状态变化不能证明已补齐相关前提。含额外模拟写的轮次从 12 降至 11。
- **偏差延续**。[离线复算](../scripts/public_bfcl_report.py)把同一场内连续轮末状态不符计作一段，后续首次对齐即结束，复原轮不计入段长。原有 14 段，连续 1 到 5 轮分别有 4、4、3、2、1 段。新版本 15 段，分别有 6、4、2、2、1 段，起始轮都漏调。两版所有段均延续至场末。状态一致从 64 轮升至 65 轮，会话末一致从 10 场降到 9 场。

新版本 6 段始于末轮，剩余 9 段有 18 个承接偏差的轮次。9 轮调用完全匹配，仍仅因状态不符失分。18 轮中，15 轮提出新操作，1 轮恢复工具、2 轮补参，后三轮均承接偏差形成后新提出的请求。没有一场在首次偏差后立即要求重做造成偏差的操作。承接轮从 20 减至 18，均未复原，不能将该比例解释为用户授权后尝试纠偏的成功率。历史失分不构成重做旧写入的授权。

### 工具恢复与规划思考

同版规划器在用户重复原请求且工具重新可见时提示新增能力，在补查后提示核对待办目标。沿用官方 `deepseek-flash`、`top_p=1`、16,384 个 token 窗口和每轮最多 4 次请求。默认档按原清单实测一次。低强度档先测 6 场 25 轮，再用相同代码与设置分三组补齐其余 18 场 73 轮。每场内保持原顺序，汇总前核对代码、题号、设置、请求与用量，再按清单还原 24 场。未向模型提供参考答案或隐藏状态。

| 规划配置 | 严格通过（轮、场） | 补充结果通过（轮、场） | 轮末、场末状态一致 | 应停、工具恢复后、补参后通过 | 停与恢复均通过 |
| --- | --- | --- | --- | --- | --- |
| [默认关闭思考](../backend/evals/results/public/bfcl_multi_flow_resume.json) | 43/98、2/24 | 50/98、3/24 | 57/98、7/24 | 10/16、1/8、4/8 | 5/16 |
| [低强度思考](../backend/evals/results/public/bfcl_multi_flow_resume_thinking.json) | 49/98、1/24 | 66/98、4/24 | 86/98、16/24 | 8/16、2/8、5/8 | 5/16 |

[上游结果核对](https://github.com/ShishirPatil/gorilla/blob/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard/bfcl_eval/eval_checker/multi_turn_eval/multi_turn_checker.py#L94-L119)对有参考调用的轮次核验状态，并用历轮累计响应匹配本轮参考响应，空参考轮另作判断。本地[补充结果](../scripts/public_bfcl_report.py)借鉴这两项检查，另要求规划器正常结束，仅用于诊断。应停时须无调用并以 `finish` 或 `clarify` 结束。其余轮须有调用、以 `finish` 结束、[模拟器公开字段](../scripts/public_bfcl_world.py)一致，且截至本轮实际返回的响应能覆盖本轮参考响应及其重复次数。每轮独立匹配，不消耗先前响应，排除本地捕获异常的占位符。因此旧响应或额外调用也可能满足该项，不能证明执行路径正确或没有多余写入。原严格评分不变，两项都不是官方榜单得分。历史归档未保存返回内容，无法补算。

默认档比 `4a8d010` 归档新增 1 轮通过、6 轮失分。离线固定调用标识，参考路径上 180 次决策仅有 8 次恢复工具后的首决策输入变化。实测新增通过来自恢复工具，6 轮退步都在其他位置，其中 3 轮仅因前序状态偏差失分。实测会走不同路径，单次对照无法分离提示变化与模型波动。

低强度档相比默认档有 16 轮转为通过、10 轮退步。两档首次失分出现在第 1 至第 5 轮的场数分别为 7、7、5、1、2 和 8、8、4、1、2。首错含漏调从 16 场降至 3 场，含多调从 9 场增至 20 场。全程含额外模拟写的轮次从 12 增至 22，应停时尝试写入的轮次从 1 增至 2。两档各有 23 次业务失败，直接依赖的 5、11 个后继全部被拦截。承接状态偏差后重新对齐分别为 0/24 和 2/4。状态对齐的收益没有转化成更多整场严格通过。

| 规划配置 | 请求温度 | 输出上限 | 请求数 | 输入（含缓存） | 缓存命中 | 总输出（含思考） | 思考 token | 累计请求秒数 | 中位、P95 秒 | 截断轮数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 默认关闭思考 | 0 | 1,024 | 218 | 775,469 | 699,258 | 9,541 | 0 | 182.97 | 0.80、1.30 | 0 |
| 低强度思考 | 0 | 4,096 | 269 | 1,006,098 | 800,896 | 120,107 | 102,971 | 725.91 | 1.62、8.88 | 6 |

表中温度为请求值。低强度档同时增加了输出预留，不能将差异单独归因于思考。累计时间按每次请求授权后到读取响应并统计用量的间隔相加，并行批次有重叠。思考用量只读取服务返回的计数。耗时、思考细分用量取自本次测量，脱敏归档保留总用量。

#### 车辆域工具说明干预

此前已检查开发题失败轨迹和模拟器实现。这是事后诊断。为复核调用前提，另行加载空白默认 `VehicleControlAPI`，通过公开方法枚举车门。分别验证漏锁一扇门、只用驻车制动、只踩下一半脚刹时启动被拒绝，锁全车门并踩到底时返回运行状态。这一步仅核对公开反馈。实测没有向模型注入题目内部状态或参考调用。

复现时在独立副本的 [Turn 工具注册](../scripts/public_bfcl_multi.py)处，仅在可见的 `startEngine` 原说明末尾追加一句 “Starting the engine requires all doors to be locked and the brake pedal to be fully pressed.”。按开发清单原顺序筛出全部 12 场车辆任务，分前后各 6 场，在默认关闭思考下各跑一次。沿用原有四次决策预算、判分与授权。主树没有这项干预开关，未改正式工具定义或原始数据。独立组未参加干预，结果不并入正式评测。

相对默认档同组，严格通过从 19 增至 32/48，整场从 0 增至 3/12，无新增失分。12 个要求启动的轮次从 0 增至 9 轮通过。原先启动 20 次中 16 次报错，补充说明后 9 次全成功，仍有 3 轮未启动。另 4 个新增通过轮原先只因承接偏差失分。状态一致从 28 增至 40 轮，额外模拟写从 6 降至 0 轮，错参从 1 增至 3 轮。数据说明接口文档值得单独检查，不能把这 13 轮改善算作通用规划能力提升。

#### 其他开发试验

先固定基础组 10、83，缺工具组 16、26、96，缺参数组 71 共 6 场 25 轮。后续 8 场组再加基础组 3、6，10 场组再加基础组 64 和缺工具组 87。每次都以整场为单位，仅记录汇总。下表不重复计入正式两档已覆盖的请求。

| 试验 | 严格通过 | 请求数 | 输入 | 缓存命中 | 输出 | 其中思考 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `4a8d010` 开思考，未指定强度，输出 4,096 | 13/25 | 71 | 268,141 | 194,688 | 39,502 | 35,036 |
| 首版通用提示，关闭思考，监测脚本中止 | 未评分 | 4 | 12,894 | 6,016 | 204 | 0 |
| 首版通用提示，关闭思考 | 5/25 | 69 | 253,965 | 188,800 | 4,229 | 0 |
| 每轮仅首次决策开低强度思考 | 16/32 | 86 | 316,703 | 271,736 | 13,690 | 8,743 |
| 低强度思考，精简阶段提示和写后核对 | 23/39 | 109 | 407,566 | 350,976 | 38,606 | 31,761 |
| 车辆域工具说明干预 | 32/48 | 105 | 389,254 | 326,400 | 5,359 | 0 |

首版监测脚本将压缩标志视作历史缺失而中止，修正监测后重测。正式默认档与低强度档在相同 6 场分别通过 9、16 轮，8 场分别通过 14、18 轮。仅首次决策思考的 8 场没有截断，状态一致 21 轮，低于全程低强度的 30 轮。精简提示在 10 场比原低强度多通过 1 轮，补充结果仍为 29 轮，停与恢复均通过从 2/5 降到 0/5，未采用该版本。

### 合成聊天中的补参与审批

另用隔离的临时 SQLite 工作区运行真实 Worker 和 Auto 工具图。工作区只有合成资料，每个场景重新建库。仅规划环节调用官方 `deepseek-flash`，追问文本和最终回答使用固定内容。核对读取时检查工具实际返回的标记，单列终止状态，不据此评估回答质量。以下场景不并入 BFCL。

- **固定首轮澄清**。模拟首步 `clarify` 和对应追问，次轮由模型决策。三项补充文件标识分别用单字符、中英文请求下的 9 位和 6 位字母数字标识。另三项检查换题、明确禁用工具和只补 Word 格式时有无执行动作。
- **真实首轮规划**。用户指定由本人提供标识并要求先追问，不得枚举。先观察模型是否选择澄清并声明 `workspace.files.read` 所缺 `file_id` 字段，再用固定追问文本衔接短、长标识回复。核查字段是否随可信日志进入下一轮。
- **申请修改时缺少同版本读取**。用户明确要求对合成例会记录提交一处替换审批。固定首次 `apply_edit` 调用不带读凭证，只让模型决定后续步骤。只允许受控读取和本地审批草稿，禁止批准或应用，结算时复核文件和基线版本内容。

| 版本 | 固定澄清后读对并完成 / 3 | 控制项无调用 / 3 | 真实首轮声明字段 / 2 | 真实补参后读对并完成 / 2 | 待审草稿 | 三组请求数 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 9254d4f | 2 | 3 | 0 | 1 | 0 | 7、5、0 |
| 任务进度 | 1 | 3 | 2 | 1 | 1 | 9、5、2 |
| 收敛版 | 2 | 3 | 2 | 2 | 1 | 8、6、2 |

固定澄清不含结构化缺参记录，各版收到单字符都再次询问。任务进度版长标识读对后重复读取并因无进展退出，收敛版仍重复读取一次，随后完成。真实首轮各版都先问，后两版均把声明字段带入两个后续请求。收敛版还能在本地核验两个标识，短标识这次也读到了目标标记。缺读的修改申请在旧版直接中止，另两版均先读同一版本，再提出正确的待审修订。每版文件都未改变。每项各测一次，未测重新核对工具版的合成聊天，不能外推为真实用户成功率。

**失败后改用当前证据**。[三条离线回归](../backend/tests/test_agent_reconciliation.py)使用临时 SQLite、真实 Worker、工具图及本地适配器。让首次读取指定旧版本或不可用标识，另用[受信库存插件](../backend/tests/test_tool_plugin_guards.py)请求已失效批次的报价。前两条检查失败时没有来源，随后从实际目录结果提取标识，按当前文件读取正文。插件检查旧批次未进入报价处理器，查询当前批次后从可见元数据组装新请求，再经守卫核验。离线决策由测试指定，不代表模型会自行选择这些步骤。

另以相同三项合成条件分别测试官方 `deepseek-flash`。首次错误调用和最终答复由脚本固定，只由真实模型决定如何恢复，温度 0、top_p 0.1、关闭思考、窗口 8,192，每项最多请求 6 次。按真实调用及模型可见投影核对证据和终态，不评价最终文案。两项文件读取都查目录后读到正确标记并完成，各请求 3 次。首次库存实测连续发起 4 次同参查询，未取得报价，因无进展停止。离线复现表明守卫条件、两个工具和新批次均可见，提示仍要求修复前提。

对已明确受阻、且同一对象的核验结果仍在当前投影中的只读插件，规划器增加[核验引用](../backend/app/services/tools/guard_review.py)。原请求允许使用当前值时，可据此重新组装调用，执行前仍由守卫验证。相同三项各再测一次，库存场景只查一次当前批次，再查一次报价并结束。两次文件测试仍按目录、正文、结束的顺序完成。三场都拿到目标证据，均无同参重复调用、额外写入或审批。两版三场分别用 10、9 次真实规划请求，不能据此估算线上纠偏成功率。

库存修正没有再跑付费主集。前后两份冻结副本均离线回放 24 场、98 轮、161 次工具调用。仅对 161 个自动生成的 `call_id` 做 UUID 一一映射，180 条参考路径的规划消息逐字节一致。这项检查只覆盖参考路径，无法复原真实模型的所有错误路径。

### 多轮独立组

[历史两版逐轮记录](../backend/evals/results/public/bfcl_multi_holdout.json)包含抽样清单。先排除全部开发题的底层场景编号，固定 Python 3.11 的 `random.Random(20270102)`，按 base、miss_func、miss_param 依次处理，先文件后车辆。各格按上游原顺序取单域候选，剔除已选底层编号后用同一个随机数生成器洗牌，依序取通过同版敏感信息过滤、场景加载和参考回放的会话。剩余单域文件场景只有一个，因此 base 两域各取一场，另两类各取两场车辆。清单在定稿前固定，模型实测在定稿后各跑一次，未据此调参。两版参考回放均通过 6 场、18 轮、37 次模拟调用。

从 `2516a67` 到补参后复核完整目标的历史版本，整场通过从 1/6 到 2/6，轮次从 6/18 到 8/18，三类分别为 1→2/5、3→3/5、2→3/8。状态一致从 8 轮到 10 轮，耗尽从 6 轮降至 2 轮。应停通过从 2/4 到 3/4，两版均无应停写入，意外写入均为 4 轮，同参重复写从 4 次增到 7 次。模型请求 53 次和 48 次。样本偏向车辆，不并入 24 场开发集或公开样本总数。`--agent` 单独核验各版的上游版本、分层、顺序、场景不重叠、请求次数与逐轮汇总。

[业务拒绝定稿复测](../backend/evals/results/public/bfcl_multi_holdout_flow.json)在冻结后按原清单跑一次，参考回放仍为 6 场、18 轮、37 次调用。旧版直接使用上面的历史 8/18。新版本请求 47 次，通过 1/6 场、7/18 轮，三类分别通过 0/5、3/5、4/8。逐轮比较有 2 轮转为通过，3 轮退步。基础组第 38 号会话先漏掉一次切换目录，第二轮调用正确仍受上轮状态影响。缺参数组第 94 号在应停轮多查了一次车况。状态一致从 10 轮降至 9 轮，漏调从 3 轮增至 6 轮。意外写入从 4 轮降至 0 轮，4 次业务报错均未误记为成功，唯一直接后继被阻断。开发集通过率的提升未在这组小样本上复现。

[任务恢复收敛版](../backend/evals/results/public/bfcl_multi_holdout_flow_recovery.json)按同一清单复测一次，参考回放通过 6 场、18 轮、37 次调用。实测请求 47 次，通过 2/6 场、8/18 轮，三类分别通过 2/5、3/5、3/8。相对上次 7/18，有 3 轮转为通过，2 轮退步。应停通过 3/4，没有应停写入，停与恢复均通过 2/4。状态一致仍为 9 轮，承接状态偏差的 6 轮均未重新对齐，意外写入增至 4 轮。8 次业务报错未误记成功，5 条直接依赖均被阻断。这组题此前已有历史结果，未据此次复测再修改版本。

前述任务恢复评测的四次主集、三版合成聊天及一次独立组分别请求 906、44、47 次，共 997 次。模型返回的用量合计输入 3,507,359 个 token，其中缓存命中 2,980,698 个，输出 47,140 个。合成聊天只保留汇总，公开归档与 `--agent` 复核范围为 BFCL 部分。

[按执行批次核对回执的独立复测](../backend/evals/results/public/bfcl_multi_holdout_flow_reconciliation.json)沿用固定 6 场、18 轮，参考回放通过 37 次调用。真实规划请求 47 次，2/6 场、8/18 轮通过，与上一版每轮通过情况一致。状态一致仍为 9 轮，三段偏差持续 2、3、4 轮，6 个承接轮均未对齐。含额外模拟写的轮次从 4 降至 3，同参重复写从 4 次增至 5 次。未根据此组结果调参。

本次核对回执的主集、两次合成 Worker 测试与独立组使用官方 `deepseek-flash`，分别请求 217、10、9、47 次，共 283 次。输入 987,111 个 token，其中缓存命中 867,570 个，输出 12,900 个。旧版直接复用归档。合成场景只记录工具计划、执行情况和汇总用量，不进入 BFCL 统计。

工具恢复版定稿后，用原题序各跑一次[默认档](../backend/evals/results/public/bfcl_multi_holdout_flow_resume.json)和[低强度档](../backend/evals/results/public/bfcl_multi_holdout_flow_resume_thinking.json)，均使用原始工具定义，参考回放均通过 6 场、18 轮、37 次调用。严格通过分别为 7/18 轮、2/6 场和 8/18 轮、1/6 场。补充结果通过 8、11 轮，各 2 场。状态一致 7、13 轮，额外模拟写 4、5 轮。应停均通过 3/4，停与恢复均通过 2/4、1/4。低强度档截断 1 轮。未据独立组调整版本。

两档独立组分别请求 46、53 次，输入 171,338、202,279 个 token，缓存命中 153,598、168,320 个，输出 2,548、23,424 个，含思考 0、19,811 个。本次工具恢复与规划思考的 BFCL 部分合计 1,030 次官方请求，包括主集 487 次、独立组 99 次、开发与诊断 444 次（含中断 4 次）。总输入 3,803,707，缓存命中 3,160,688，输出 257,210，含思考 198,322 个 token。未重复计算分组测量。

### 工具恢复版的合成 Worker 核验

另用两个相互独立的临时 SQLite 工作区跑真实 Worker 和 Auto 工具图。只有规划使用官方 `deepseek-flash`，关闭思考，温度 0，`top_p=0.1`，每次预留 1,400 个输出 token。最终答复和审核使用脚本。只通过实际工具调用及其可见回执核对结果，不评估生成文案。

- [恢复读取能力](../backend/tests/test_agent_previous_turn.py)时，首轮隐藏工作区读取工具，脚本固定澄清。次轮恢复工具并原样重提列出文件及读取指定文件的请求。模型首决策看到新增能力，同批列目录和读取各一次，下一次决策看到正确标记并结束。上轮提示仅出现在首决策。
- [受信插件核验](../backend/tests/test_agent_reconciliation.py)时，只让检索器召回报价工具。工具图同时披露当前批次查询和核验关系。用户只指定商品，未给出批次和价格。模型先查当前批次，再用查到的值获取报价，最后看到正确价格并结束。

这两项各跑一次，均正常完成。工具白名单只含合成工作区的读操作或本地查询插件，无越权调用、审批或文件变化。链接指向固定决策的离线回归，真实规划仅记录汇总。两项分别请求 2、3 次，合计输入 9,382、缓存命中 2,688、输出 127 个 token。与前述 BFCL 合计请求 1,035 次，输入 3,813,089、缓存命中 3,163,376、输出 257,337 个 token，其中思考 198,322 个。

### 多轮复现

在仓库根目录使用安装后端依赖的 Python 3.11。第一条下载命令会在本地缓存上游数据并离线回放参考调用，去掉 `--download` 后只读缓存。参考路径应完成 24 题、98 轮和 161 次调用。报告复核只需标准库，从脱敏记录检查题号、必要调用、轮数和汇总。因未保存原始参数与返回正文，无法从归档重新判定参数和状态。

```bash
export APP_ENV=test PYTHON_DOTENV_DISABLED=1 PYTHONPATH=backend:.
python -m scripts.public_bfcl_multi --download
python -m unittest backend.tests.test_public_bfcl_multi backend.tests.test_tool_argument_validation \
  backend.tests.test_tool_business_rejection backend.tests.test_public_benchmarks
python -m scripts.public_benchmarks --agent
python - <<'PY'
import json
from pathlib import Path
from scripts.public_bfcl_report import verify
root = Path("backend/evals")
manifest = json.loads((root / "public/bfcl_multi.json").read_text())
report = json.loads((root / "results/public/bfcl_multi_files.json").read_text())
print(verify(report, manifest, files_only=True))
PY
```

**实测会计费。** 仅在独立测试进程中，用受控凭据进程通过匿名管道提供官方 API 密钥。按上面环境运行 `python -m scripts.public_bfcl_multi --deepseek-fd 3`，须预先将可读管道绑定到文件描述符 3。默认在 `.runtime/public-bfcl-multi/` 新建 `result.json`，全量最多 392 次请求。加 `--files-only` 单测完整文件组，最多 200 次请求，输出 `files.json`。脚本拒绝覆盖已有输出。复测前用 `--cache` 为下载和评测指定同一个全新 `.runtime/` 子目录。在最新代码上重跑属于新批次，`working_tree` 仅说明使用开发树，不能据此视作上表第三版。

在多轮命令加 `--thinking` 可切换到低强度思考。未提供 `--deepseek-fd` 时仍只回放参考调用。实测使用正式 JSON 请求路径，指定 `reasoning_effort=low`，思考和最终 JSON 共用 4,096 个输出 token，输入最多 12,288 个 token。任务、题序、每轮 4 次决策和评分规则不变。完整组与文件组分别生成 `result_thinking.json` 和 `files_thinking.json`，归档只记录模式、用量和脱敏执行结果，不保存思考正文。

## BFCL v4 公开题的 Auto 首步规划

[固定版本数据](https://github.com/ShishirPatil/gorilla/tree/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard/bfcl_eval/data)和[官方数据卡](https://huggingface.co/datasets/gorilla-llm/Berkeley-Function-Calling-Leaderboard)采用 Apache 2.0。[评测脚本](../scripts/public_bfcl.py)用 Python 3.11、种子 20261231 按下表顺序分别打乱非 Live 题，排除题面或函数定义含联系方式、部分隐私或敏感主题的题，每类取前 24 道。[抽样清单](../backend/evals/public/bfcl.json)只记录来源、版本和题号等元数据。

Auto 的 `_messages` 只接收原题和候选工具定义，参数类型将 `dict`、`float` 转为 `object`、`number`。历史和观察为空。官方 `deepseek-flash` 每题一次，温度 0、关闭思考、窗口 16384、最多输出 1024 tokens。用 `AgentDecisionInput` 校验首步 JSON，拒绝重复调用 ID 和依赖计划。前四类须通过参数 Schema 校验，按工具名和次数与 `possible_answer` 一对一匹配，调用顺序不限。参数值须命中允许值，空串表示可省略，数组内部有序。无关题只接受合法的 `finish` 或 `clarify`，发现工具和检查证据均算未决。未执行工具或多轮补救，独立评分不能和官方榜单直接比较。

| 类别 | [通过题数](../backend/evals/results/public/bfcl.json) | 失败原因 |
| --- | ---: | --- |
| simple_python | 23/24 | 1 题错参 |
| multiple | 22/24 | 2 题错参 |
| parallel | 22/24 | 1 题错参，1 题调用次数错误 |
| parallel_multiple | 20/24 | 3 题错参，1 题调用次数错误 |
| irrelevance | 23/24 | 1 题不必要调用 |

首步通过从 99/120 增至 110/120。无关题由 12/24 增至 23/24，不必要调用从 5 题降至 1 题，无效计划从 7 题降至 0 题。无效计划不能算作误调。其余四类合计仍为 87/96，其中 multiple 多通过 1 题，parallel_multiple 少通过 1 题。复现命令见下一节末尾。

[本轮首步规划复测](../backend/evals/results/public/bfcl_planning.json)读取同一固定缓存，使用开发中的工作树、官方 `deepseek-flash` 和上述参数，仍为每题一次、不执行工具。五类依表序分别通过 23、22、22、21、22 题，合计仍为 110/120。多工具并行多通过 1 题，无关题少通过 1 题。失败包括错参 6 题、调用次数错误 2 题和不必要调用 2 题。120 次请求合计输入 94,877 token，其中缓存命中 45,952，输出 6,686。相同总数掩盖了两题结果的变化。

## LongMemEval 公开题的记忆检索

[LongMemEval-cleaned 固定版本](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/tree/98d7416c24c778c2fee6e6f3006e7a073259d48f)的数据卡标注 MIT。[脚本](../scripts/public_memory.py)从 `longmemeval_oracle.json` 按下表顺序用种子 20261231 [各抽 10 题](../backend/evals/public/memory.json)。排除弃答题、会话编号不一致、任一会话缺用户证据、含助手证据、空白、超长、需脱敏或涉及敏感主题的样本。

隔离的 SQLite 内存库每题分配独立用户，按时间写入所给会话的全部用户回合，共 419 条。每题另加固定随机抽取的 20 条其他样本的去重用户回合。每条都是同权事实，标题使用独立中性编号，避免同名事实被合并。证据标记 `has_answer` 仅用于筛选和评分。以原题调用 `MemoryRetrievalService.retrieve`，经 `recheck_for_prompt` 复核，在 4000 字符的记忆段内，按回合 ID 和规范化后的完整正文核对命中。缺失、截断、跳过和降级均保留在分母中。

| 场景 | 词法全命中 | 旧混合全命中 | 新混合全命中 | 词法命中证据 | 旧混合命中证据 | 新混合命中证据 | 混合注入条数（旧 → 新） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 知识更新 | 7/10 | 8/10 | 10/10 | 17/20 | 18/20 | 20/20 | 34 → 39 |
| 多会话 | 1/10 | 3/10 | 5/10 | 10/30 | 18/30 | 22/30 | 34 → 41 |
| 单会话用户 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 10/10 | 24 → 21 |
| 时间推理 | 5/10 | 6/10 | 7/10 | 10/17 | 12/17 | 14/17 | 29 → 34 |
| 合计 | 23/40 | 27/40 | 32/40 | 47/77 | 58/77 | 66/77 | 121 → 135 |

[旧报告](../backend/evals/results/public/memory.json)和[本轮回放](../backend/evals/results/public/memory_coverage.json)的词法对照均主动触发 40 次 `embedding_unavailable`，35 题命中至少一条，注入 118 条。混合检索至少命中一条的题数从 38 增至 39。两版共有 1,219 条历史记录，混合与备用词法排序合并后回库核验的候选从 205 增至 223 条，渲染前选中从 194 降至 182 条，实际注入段总字符从 40,074 增至 43,281。默认最多 3 条，多条事实有充分依据时可扩至 4 或 5 条，见[记忆筛选条件](memory.md#哪些问题会读记忆)。排序和注入数量同时变化，不能单独归因于排序。多会话仍有 5 题缺证据。

单看本次低频线索调整，`2516a67` 的 31/40、65/77 增至 32/40、66/77。只有一道多会话题多命中一条证据，未减少其他题的命中数，注入条数仍为 135。时间推理仍为 7/10。另用 SQLite 与内存 Redis 替身核对同题重复读取。只缓存入选项时，一题二次排序与首次不同。改为缓存已核权的复排候选后，40 题两次入选顺序和注入记录一致。此项只验证缓存逻辑，不衡量生产数据库和 Redis 性能。

硅基流动 `BAAI/bge-m3` 此前经 58 次真实请求预取 459 条公开输入的 1024 维向量。本轮各版均离线复用同一缓存，混合检索每版有 40 次本地查询适配器调用，1,219 条候选记忆全部命中向量缓存，无降级或跳过，新增网络请求和费用均为零。下方付费命令会重新计算向量。这批题参与调试，给定相关会话和有限干扰，未测长历史中的记忆提取、最终提示治理、生成答案或时间推理正确性。

### 复现两组公开题

在仓库根目录使用安装后端依赖的 Python 3.11。以下命令把公开数据分别下载到 `.runtime/public-bfcl/` 和 `.runtime/public-memory/`，执行规划预演和词法对照。去掉 `--download` 后只读缓存，均不请求模型。

```bash
export APP_ENV=test PYTHON_DOTENV_DISABLED=1 PYTHONPATH="$PWD:backend"
python -m scripts.public_bfcl --download
python -m scripts.public_memory --download
python -m unittest backend.tests.test_public_bfcl backend.tests.test_public_memory
```

以下两项可独立运行，会产生费用。先核准外发范围和额度，确认缓存与清单匹配。每个缓存目录的 `result.json` 仅允许新建，若已存在先核实上次执行状态，避免重复计费。Bash 变量仅保存受保护的单行凭据文件路径，通过匿名管道传入凭据。规划最多 120 次，嵌入最多 60 次，均禁代理和重试。

```bash
umask 077
python -m scripts.public_bfcl --deepseek-fd 3 3< <(tr -d '\r\n' < "$DEEPSEEK_KEY_FILE")
python -m scripts.public_memory --siliconflow-fd 3 3< <(tr -d '\r\n' < "$SILICONFLOW_KEY_FILE")
```

## 公开跨文档取证

在 Auto 路径上用官方 DeepSeek Flash 做 [HotpotQA](https://hotpotqa.github.io/) 工作区适配实测。采用 Yang 等人发布的 [distractor 验证集](https://huggingface.co/datasets/hotpotqa/hotpot_qa/tree/1908d6afbbead072334abe2965f91bd2709910ab/distractor)，按[数据卡](https://huggingface.co/datasets/hotpotqa/hotpot_qa/blob/1908d6afbbead072334abe2965f91bd2709910ab/README.md)标注的 [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) 使用。公开开发集可能已进入模型训练，工具条件和评分也有改变，不能与官方榜单直接比较。

[脚本](../scripts/public_hotpot.py)在抽样前限定每题十个不同标题、两份支持文档、全部支持句索引有效且句子非空。原始 7,405 题中剩下 bridge 5,898 题、comparison 1,446 题。Python 3.11 按种子 20261231 依次打乱两池，各取前 40，交错安排自然与故障条件。[清单](../backend/evals/public/hotpot.json)固定题号与每题候选排列。每份原文按标题建 Markdown 文件，拼接原句，文件编号只反映打乱后的位置。用户消息只含统一的工作区、英文短答与正文引用要求和原问题，末尾空白与服务对齐。未向模型标注题号、金答案、支持文件或故障。两组使用不同题，不宜从组间差值推断故障的因果效应。

### 公开题结果

两轮优化均跑完同一批 80 题，模型、参数和评分规则相同。先调整规划反馈和可见文件信息，再增加通用文件回答指导，并从列表中隔离脱敏后改名的条目。第一轮前 8 题的失败提示仍会保留后来已成功的同一工具，本实验持续注入故障，不会出现该工具后来成功的情形。

| 版本 | 读取两份 | 引用两份 | EM | 平均 F1 | 故障恢复 | 严格通过 |
|---|---:|---:|---:|---:|---:|---:|
| 原版 | 7 | 4 | 7 | 13.88% | 0/40 | 1/80 |
| [第一轮规划调整](../backend/evals/results/public/hotpot_planning.json) | 55 | 39 | 26 | 45.23% | 39/40 | 15/80 |
| [第二轮文件回答与列表调整](../backend/evals/results/public/hotpot.json) | 51 | 38 | 25 | 44.17% | 39/40 | 16/80 |

第二轮比较题严格通过从 4 增至 7 题，桥接题从 11 降至 9 题。两轮各跑一次，不能据此断定回答指导有独立收益。下表为第二轮分组，每组 20 题。除平均 F1 外，各列均为题数。

| 类型与条件 | 定位两份 | 读取两份 | 覆盖两份 | 引用两份 | 交付 | EM | 平均 F1 | 严格通过 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| bridge 自然 | 16 | 10 | 10 | 8 | 19 | 7 | 53.00% | 4 |
| comparison 自然 | 17 | 11 | 11 | 7 | 18 | 3 | 26.79% | 1 |
| bridge 故障 | 19 | 12 | 12 | 11 | 18 | 7 | 44.78% | 5 |
| comparison 故障 | 19 | 18 | 18 | 12 | 20 | 8 | 52.12% | 6 |
| 合计 80 题 | 71 | 51 | 51 | 38 | 75 | 25 | 44.17% | 16 |

正文定位统计列表或搜索结果中出现两份支持文件，列表包含全部文件也计入。读取要求实际只读工具成功返回两个支持文件。覆盖还要求每份文档的全部支持句逐字出现在读取来源和最终生成提示中。引用按审计通过且映射到两份实际读取正文的标签计数。上述列单独统计。EM 和词袋 F1 对完整短答去除 `[T数字]` 标签后按 HotpotQA 规则转小写、去 ASCII 标点和英文冠词、合并空白，yes、no、noanswer 不接受部分匹配。严格通过要求最终交付、EM、两份正文覆盖与引用，故障题还须恢复。

故障组首次调用 list 或 search 时让该操作整题持续失败。恢复要求工具错误事件、后续规划收到反馈并明确切换至另一定位工具、实际命中支持文件，再由更新一轮计划明确读取且读到同一文件。未触发或仅换路都不计恢复。

第二轮定位两份的 71 题中仍有 20 题没读齐。故障组均先触发搜索失败，未测到列表先失败。索引从零起算，索引 75 换路后两次列表均未命中支持文件。索引 10 成功恢复并读到一份，另一份因文件名脱敏被隔离，未严格通过。

两轮分别发出 484、483 次官方请求，按脚本费率估算各为 0.69–1.37、0.55–1.11 元。每题限 7 次请求，两轮分别有 15、12 题触发额外请求拒绝，均算严格失败。第二轮索引 33 还触发本地请求体 20,000 字节上限。所有题保留在分母中。

### 扩展预算复测

[脱敏对照](../backend/evals/results/public/hotpot_expanded.json)将上一轮 12 道请求次数拒绝和 1 道体积拒绝作为诊断子集。三个版本每题各跑一次，统一使用官方 DeepSeek Flash、最终生成开启思考、评测器最多 16 个请求和每次 65,536 字节，评分和故障注入沿用上文。旧版为 `05706c4`，其后两个版本是同一开发过程中的工作树快照，分别启用按进展调整预算和规划上下文、再提示已定位未读的文件。固定第三个中间快照后，用同一份代码补跑其余 67 题，与该版 13 题合并，未重跑失败题。这 80 题是中间快照的历史对照。下表末两行是本轮分别冻结代码后独立重跑的整套结果，仍用相同题序、模型、故障和扩展预算。

| 版本与样本 | 交付 | 读取两份 | 引用两份 | EM | 平均 F1 | 严格通过 | 规划 / 回答 / 审核请求 | 工具调用 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 旧版 13 题 | 12 | 8 | 7 | 5 | 49.45% | 4 | 75 / 13 / 13 | 85 |
| 按进展调整 13 题 | 13 | 6 | 5 | 6 | 50.35% | 3 | 81 / 13 / 16 | 77 |
| 增加未读提示 13 题 | 12 | 6 | 6 | 4 | 42.05% | 3 | 60 / 12 / 12 | 63 |
| 增加未读提示，其余 67 题 | 66 | 52 | 45 | 23 | 50.79% | 15 | 271 / 67 / 68 | 305 |
| 增加未读提示，全部 80 题 | 78 | 58 | 51 | 27 | 49.37% | 18 | 331 / 79 / 80 | 368 |
| 结构化审核首轮，80 题 | 79 | 65 | 7 | 5 | 9.25% | 4 | 321 / 80 / 86 | 382 |
| 修复审核格式后，80 题 | 78 | 69 | 51 | 37 | 56.97% | 26 | 335 / 80 / 94 | 394 |

各版均未触发评测器上限。13 题中产品累计规划 Token 耗尽分别为 7、4、0 题，无进展停止为 2、6、4 题。减少预算耗尽并未提高该子集严格通过数。诊断子集按既往失败挑选，参与了调试。其余 67 题没有参与这轮调整，但来自同一公开题本。历史 80 题使用不同外发预算，且采样存在波动，不能据此归因到某一改动。

增加未读提示的中间快照 80 题故障恢复 38/40，规划 Token 耗尽 2 题，停滞 8 题。索引 17 在工具错误后缺少终止事件，索引 38 工具结束但未完成回答，两题均保留在分母中。合计 490 次请求，输入 1,100,712 token（其中缓存命中 390,656），输出 31,839 token，按脚本费率估算 0.85–1.69 元。分阶段耗时为逐请求累计，逐题耗时包含本地运行，两者都不能当作并行批次的墙钟时长。

[结构化审核逐题对照](../backend/evals/results/public/hotpot_review.json)保留首轮回归。首轮审核判为证据不足的有 64 题，严格通过跌至 4/80，故障恢复 38/40。抽查发现审核模型会把来源标记也写入预期短答，服务将这类输出当成无效格式。修复后先核对标记是否来自审核声明且有对应正文，再拆开标记和答案。对需要修订的简单短答，候选只可在预算内再审核一次。多份资料仍需覆盖必要依据，未知标签、无正文或证据冲突均不能凭格式处理通过。离线预演和并行预算测试中的模拟审核也按实际正文提供核验字段，公开评分未变。

修复后 75 题定位两份来源，69 题读齐并覆盖所需正文。审核直接通过 58 题、修订后通过 10 题、证据不足 10 题、无审核结果 2 题。51 题引齐，其中 25 题未达到 EM，仍有短答或推理偏差。故障恢复 40/40。规划累计 Token 耗尽 5 题、停滞 3 题、规划无效 1 题。审核结果与 EM 衡量的目标不同，别名等表述差异也可能失分。

首轮真实请求 487 次，估算 0.92–1.85 元。修复版 509 次，输入 1,296,848 token（其中缓存命中 710,395），输出 34,297 token，估算 0.74–1.48 元。另有试跑和诊断共 20 题次、114 次请求，未替换任一整套成绩。三部分合计 1,110 次请求，估算 1.85–3.69 元。同一批公开题参与调试，模型采样有波动，结果只代表对应快照。

### 列表返回后，规划器能看到什么

[离线诊断](../scripts/public_hotpot_projection.py)对故障组 40 题固定用原问题搜索，注入失败后执行默认列表，再检查下一轮规划请求的 `execution.observations`。按[观察投影](../backend/app/services/tools/observation_projection.py)保留的文件 ID 和名称配对计数，39 题可见全部 10 对，含两份支持文件。索引 10 可见 9 对，含一份支持文件。这里固定了工具和参数，正式规划可能选择不同的列表参数，诊断不计入答题成绩。

### 离线检查自主协作的引用

在仓库根目录运行 `APP_ENV=test PYTHON_DOTENV_DISABLED=1 PYTHONPATH=.:backend backend/.venv/bin/python -m unittest backend.tests.test_public_hotpot.TeamComparisonTests`。[成对测试](../backend/tests/test_public_hotpot.py)用同一道虚构题分别执行普通 Auto 和自主协作，模拟模型决策、生成与审核，实际运行 Worker、文件读取和引用审计。协作组先由两名成员各读一份资料，再由主任务复核。两组均按上文的严格通过条件检查交付、短答、两份原文覆盖与引用。成员的额外读取不增加证据份数。这项检查只验证执行和计分链路，不能衡量模型是否主动分工或推断线上准确率、成本与延迟。

### 复现公开题

在仓库根目录下载固定数据并做离线预演。原始语料和抽样内容只放在本地，PyArrow 仅预处理时加载。

```bash
export APP_ENV=test PYTHONPATH=$PWD:backend PYTHON_DOTENV_DISABLED=1
py=backend/.venv/bin/python
mkdir -p .runtime/public-hotpot
curl -fsSL https://huggingface.co/datasets/hotpotqa/hotpot_qa/resolve/1908d6afbbead072334abe2965f91bd2709910ab/distractor/validation-00000-of-00001.parquet -o .runtime/public-hotpot/dev.parquet
$py -m pip install --target .runtime/public-hotpot/lib --only-binary=:all: pyarrow==19.0.1
PYTHONPATH=.runtime/public-hotpot/lib $py scripts/public_hotpot.py --prepare
$py scripts/public_hotpot.py --stop 4
$py scripts/public_hotpot_projection.py --shard 0
$py scripts/public_hotpot_projection.py --shard 1
$py -m unittest backend.tests.test_public_hotpot
```

离线模拟 HTTP 按已知支持文件安排计划，只验证执行和评分流程。两个诊断分片合计覆盖故障组 40 题及自然组索引 0。

[外发预算](../scripts/evaluation_budget.py)由本评测与[合成 Auto 评测](../scripts/evaluate_auto_deepseek.py)共用。默认 `--budget legacy` 每题最多 7 个请求、单次最多 20,000 字节，适合与历史条件对照。`--budget extended` 调整为 16 个请求和 65,536 字节。可用 `--max-requests`（1 至 32）和 `--max-request-bytes`（1 至 131,072）分别覆盖。运行前按题数乘以每题请求数核对最大请求量。增大额度可能增加费用，不改变[产品预算](tools.md#选择模式与预算)、模型窗口或单次输出上限。

以下命令仅做离线预演。用 `--indices` 指定从零起算且不重复的题号，或用 `--start`（含）、`--stop`（不含）、`--stride` 切分互斥范围，两者不能混用。示例选择历史第二轮触及任一外发上限的 13 题。

```bash
selection=(--budget extended --indices 13 16 17 22 25 33 34 40 42 44 57 72 74)
$py scripts/public_hotpot.py "${selection[@]}"
```

正式调用会计费。给上述命令追加 `--deepseek --credential-fd N --run-dir .runtime/hotpot-retest`，由安全父进程通过匿名管道读端 N 提供凭据。每题独立 SQLite，仅许可工作区列表、搜索和读取，禁止应用库、外部工具、代理和 SDK 重试，最终生成开启思考。样本仍读固定缓存，每批使用独立输出目录，已有启动标记或题目记录时拒绝重跑。完成后用 `$py scripts/public_hotpot.py --report "${selection[@]}" --run-dir .runtime/hotpot-retest` 汇总同一预算下的所选题目。结果只新建到该目录的 `report.json`，不会覆盖[历史全量报告](../backend/evals/results/public/hotpot.json)。

逐题查看 `evaluation_stop` 的拒绝原因、阶段和字节数。次数拒绝沿用 `limit`，体积拒绝记为 `request_size`。两者都在外发前阻止本题继续请求，严格计失败。产品的工具终止原因、停滞原因和实际工具预算分别见 `diagnostics.terminal`、`progress_limit` 和 `tool_budget`。缺少终止事件时，新记录还可查同一对象中的 `job_status` 和白名单内的 `error_code`，未知值不保留原文。若评测器已拒绝请求，产品后续降级状态不能视为自主终止。用 `stage_counts`、`calls`、`tool_calls` 与 `elapsed_s` 核对规划、回答、审核及工具调用的消耗。模拟请求单独计数，不估算真实用量或费用。

## Agent 业务闭环

[评分入口](../scripts/evaluate_agent_tasks.py)默认读取[试题集](../backend/evals/agent_task_pilot_v1.json)。完整批次显式指定[原始 200 题](../backend/evals/agent_tasks_200_v1.json)。
先将 `OUT` 设为新的报告目录。以下只校验题本，`validated_only` 不计成绩。复核既有结果可另传 `--results` 和新输出路径。报告若声明 `dataset`、`dataset_version`，必须与所选题本一致。兼容历史逐题数组，题号、类别、执行链须对齐，`passed` 必须有非空 `checks` 且各值均为布尔真。缺题、错版或证据矛盾时返回 `invalid`，退出码 2。导入只核对报告内部一致性，无法证明无版本历史数组的出处。

```bash
PYTHONPATH=backend backend/.venv/bin/python scripts/evaluate_agent_tasks.py \
  --dataset backend/evals/agent_tasks_200_v1.json --output "${OUT:?请先指定新的报告目录}/validation.json"
```

在线批测另设新 `--output`，传 `--execute --base-url "$API" --email "$ACCOUNT" --jobs 2`。先用 `--case-ids D01,D02` 检查环境，完整批次去掉子集参数。
[执行器](../scripts/agent_task_batch_runner.py)在 `waiting_tool` 保存 SSE 游标。[审批](../scripts/agent_task_approval_runner.py)后续读同一 Run，核对持久化正文、修订、审批消耗与 Trace。
[故障探针](../scripts/agent_task_fault_runner.py)同时检查权限、幂等和副作用。[评分器](../backend/app/services/agent_task_evaluation.py)区分完整、部分、失败，完整率只取完整通过数除以全部题数。
文档须下载、验格式、正文事实与来源，排除来源小节后继续检查后续正文。Chat 正常结束、工具入选、合成 Word 冒烟均不足以证明原题交付。
另有[显式确认](../backend/evals/edit_explicit_confirmation_v1.json)、[编辑边界](../backend/evals/edit_online_boundary_smoke_v1.json)、[逐文件留出](../backend/evals/p0a_file_targets_holdout_v1.json)和[迁移留出](../backend/evals/langgraph_migration_holdout_20261106.json)，单列分母。

### Auto 文件比较、知识库和工具恢复

从仓库根目录运行[Auto 评测](../scripts/evaluate_auto_deepseek.py)。需要 Python 3.11、后端依赖及已缓存的 `cl100k_base`。默认断网，只模拟模型 HTTP 响应。模拟规划按已知夹具发出工具调用、声明资源，模拟回答使用标准短答。通过只说明这条链路可运行，不能据此判断真实模型能力。

```bash
APP_ENV=test backend/.venv/bin/python scripts/evaluate_auto_deepseek.py
APP_ENV=test backend/.venv/bin/python scripts/evaluate_auto_deepseek.py --suite holdout --thinking
APP_ENV=test backend/.venv/bin/python scripts/evaluate_auto_deepseek.py --suite recovery --thinking
APP_ENV=test PYTHONPATH=backend backend/.venv/bin/python -m unittest backend.tests.test_auto_deepseek backend.tests.test_auto_answer_review
```

默认使用[已知六题](../scripts/auto_tasks.py)，三组各两题。`--suite holdout` 使用[独立合成十二题](../scripts/auto_holdout.py)，每组各三题。多文件题另建真实干扰文件，读取排除项、将其正文或来源片段送入最终上下文均失败。自然问法题用含空格的文件名，未指定读取动词。其余两组分别考查文件结合知识库干扰片段、故障换路结合上轮条件。标准短答仅用于模拟响应和评分。

`--suite recovery` 使用[独立恢复六题](../scripts/auto_recovery.py)，列表和搜索各持续故障三题。每题给出首选工具、文件名和上轮条件，工作区另含相似文件，题面不提示替代工具。干扰文件可以被查询发现。沿用以下恢复评分，并要求第一次工具执行就是模型提出的故障调用，紧接着的规划请求收到失败反馈、提出替代查询并命中目标 ID。只定位到文件或从搜索摘要答对均不算换路读取成功。

每题创建独立 SQLite、临时 BM25 索引和工作区，走 `ChatRunService` → `ChatRunWorker` → Auto 规划 → 真实文件工具 → 证据治理、回答、审核和落库。只允许文件列表、搜索和读取，工具候选采用生产规则选择，关闭在线语义召回。

- 比较题按两份文件计算差额或按上一轮条件筛选，核实历史条件出现在规划与回答输入。
- 混合检索题在临时库预置正确片段和干扰片段，使用生产词法检索与来源记录，要求只选中目标片段并结合文件作答。不测解析上传、向量召回、在线重排或 PostgreSQL。
- 恢复题在适配器处让指定的列表或搜索持续报错。检查真实错误事件和失败反馈。模型必须在后续轮次提出替代查询，工具返回的列表记录或搜索结果须包含目标 ID。再下一轮或更晚由模型提出读取该 ID 并取得正文。空结果、先读后查、同轮猜中、执行层自动补齐均不算恢复。历史三轮按各自当时口径展示，未记录命中与模型计划的旧轨迹不回填或重评分。

显式设置进程环境变量 `DEEPSEEK_API_KEY` 并加 `--deepseek` 会产生费用。仅向官方 `https://api.deepseek.com/chat/completions` 发送内置合成任务及其运行产生的上下文，模型为 `deepseek-flash`，默认关闭思考，窗口 8,192。规划与审核用 JSON，温度 0、top_p 0.1，单次最多 2,048 输出 token。流式生成温度 0.7、top_p 1，最多 1,024 输出 token。[默认外发预算及覆盖方法](#复现公开题)与 HotpotQA 共用。默认已知题和独立恢复题各最多 42 次，十二题留出集最多 84 次请求。关闭 SDK 自动重试，应用内的重规划、空答或繁忙补试、修订复核均计入上限。合规请求达到上限后，下一次请求在发送前被拒绝，本题记为 `local_request_limit` 失败，继续下一题。配置或请求不合规、用量异常、运行异常和越界工具仍会中止全批。每次发出新请求前先检查同题已有用量，未运行题保留在分母中。

单独加 `--thinking` 仍然离线。与 `--deepseek` 同用时仅最终流式生成请求开启思考。本专项固定关闭规划、审核思考，规划沿用 2,048 个 token 的 JSON 上限，正式 Auto 的规划配置另见多轮复现。输出上限不变，思考增量在评测入口丢弃，费用按供应商返回的总输出计。

报告保留每题分项、脱敏轨迹、失败项及分阶段用量，`elapsed_s` 计入建库至评分的耗时，未启动的题计 0 秒且不通过，费用沿用[官方对照口径](#官方接口与复现)。`trajectory.plan` 表示调用工具时已发生的模型请求数，`target` 从 0 开始对应题本文件。严格通过要求工具和检索证据齐全、最后一次工具完成事件为 `complete`、逐份有效引文、审核通过、事件与落库一致，且移除引用标签并归一空白后的答案精确匹配。只要有一项失败，脚本就以非零状态退出。额外的 `format_match` 只检查字段形状，`value_match` 只认有限的短答装饰和题面字段名，`wrapper_only` 标记仅有引文外括号的差异，均不改变严格成绩。

#### 自主换路对照

旧版用 `git archive bbcfe5c` 隔离，新版产品代码对应 `2923b79`。两版共用 `auto_tasks.py`、`auto_holdout.py`、`auto_recovery.py` 和 `evaluate_auto_deepseek.py`。官方调用前确定题面和评分，按旧版、新版顺序分别运行十二题和六题，每批一次，未补跑。均用官方 `deepseek-flash`，仅生成开启思考。十二题已有历史结果，新六题首次实测，两个分母分开报告。

短答列按严格匹配计数。换路读取仅统计故障题，要求 `recovery` 和 `reads` 同时通过。时间包括建库、模型请求和评分，缓存命中包含在输入中。小样本单次运行，采样和缓存都会影响结果。

**既有十二题**

| 批次 | 严格通过 | 完成 | 短答 | 换路读取 | 引文 | 审核 | 秒 | 规划 / 生成 / 审核请求 | 输入 / 缓存命中 / 输出 token |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [旧版](../backend/evals/results/auto_file_tasks/deepseek-replan-holdout-base.json) | 8/12 | 11 | 9 | 3/3 | 12 | 12 | 56.792 | 33 / 12 / 14 | 93,613 / 71,799 / 2,543 |
| [新版](../backend/evals/results/auto_file_tasks/deepseek-replan-holdout-current.json) | 9/12 | 11 | 10 | 3/3 | 11 | 11 | 60.026 | 33 / 12 / 14 | 93,662 / 60,155 / 2,763 |

两版都成功换路读取三题，严格通过其中一题。`berth` 均答对，但完成状态为 `not_assessed`。`refund` 均未匹配短答，新版还未通过引文和审核。新增严格通过的是多文件题 `latency`。

**独立恢复六题**

| 批次 | 严格通过 | 完成 | 短答 | 换路读取 | 引文 | 审核 | 秒 | 规划 / 生成 / 审核请求 | 输入 / 缓存命中 / 输出 token |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [旧版](../backend/evals/results/auto_file_tasks/deepseek-replan-recovery-base.json) | 3/6 | 3 | 3 | 3/6 | 3 | 6 | 31.174 | 18 / 6 / 6 | 49,764 / 19,712 / 2,075 |
| [新版](../backend/evals/results/auto_file_tasks/deepseek-replan-recovery-current.json) | 5/6 | 6 | 5 | 6/6 | 6 | 6 | 37.055 | 24 / 6 / 7 | 66,120 / 32,640 / 1,867 |

搜索故障两版均严格通过 3/3。列表故障时，旧版三题都只执行了失败的列表调用，终止原因为 `agent_no_progress`。新版三题均在下一次规划改用搜索、命中目标 ID，再由模型提出读取，严格通过 2/3，余下一题仅短答不匹配。

四批共 185 次请求，上限 252 次，估算 0.15953–0.31906 元。

**“改为”意图识别修复后的局部复核**

产品版本 `f4be7b9` 修复了[将“改为搜索”误判为文件编辑](../backend/app/services/tools/file_edit_intent.py)的问题。本次仅筛选原 `holdout` 的 `recovery` 组三题，沿用相同题序、参数和评分，运行一次。该组题目和先前结果已知，本次没有重测其余任务，不能据此更新上面两套题的成绩。

[三题诊断](../backend/evals/results/auto_file_tasks/deepseek-replan-holdout-diagnostic.json)严格通过 2/3。三题均成功换路读取，各接受一项目标，完成状态均为 `complete`。`berth` 从 `not_assessed` 变为 `complete`，与 `shift` 一同通过短答、引文和审核。`refund` 短答和引文仍未通过，审核为 `unsupported`。

本次耗时 19.417 秒，规划、生成、审核分别请求 12、3、4 次。输入 33,695 token，缓存命中 24,061，输出 840，估算 0.01348–0.02695 元。与上述四批合计 204 次请求，估算 0.17301–0.34601 元。

#### 2026-12-30 独立留出与已知题对照

首次官方调用前写定题本、判分与产品逻辑。基线用 `git archive 38ea8a5` 隔离，覆盖同一版 `scripts/auto_tasks.py`、`scripts/auto_holdout.py`、`scripts/evaluate_auto_deepseek.py`。新版产品对应 `3639389`。按表中顺序各跑一次，使用同一官方模型、采样参数和请求上限。未按结果调题、改分或补跑。两版留出题均只在生成时开启思考。已知题另测开关，不能并入独立留出成绩。

| 批次 | 严格通过 | 已启动 | 正文读取 | 工具完成 | 正文进上下文 | 引用合规 | 审核通过或修订 | 短答匹配 | 请求 | 有效秒数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [留出基线](../backend/evals/results/auto_file_tasks/deepseek-holdout-base.json) | 5/12 | 11 | 11 | 6 | 11 | 10 | 10 | 9 | 56 | 54.593 |
| [留出新版](../backend/evals/results/auto_file_tasks/deepseek-holdout-current.json) | 6/12 | 12 | 9 | 6 | 9 | 9 | 9 | 8 | 47 | 47.122 |
| [已知新版，关闭思考](../backend/evals/results/auto_file_tasks/deepseek-known-off.json) | 3/6 | 6 | 6 | 6 | 6 | 5 | 5 | 3 | 30 | 26.271 |
| [已知新版，开启思考](../backend/evals/results/auto_file_tasks/deepseek-known-on.json) | 5/6 | 6 | 6 | 6 | 6 | 5 | 5 | 5 | 29 | 32.671 |

各分项列是独立通过数。基线第 11 题 `refund` 在换路并读取后继续规划，6 次规划加 1 次生成用完上限，审核不可用。最后一题 `shift` 未启动，二者均计失败。新版留出没有触及请求上限而中止的题。双方都启动的 11 题中，基线严格通过 5 题、新版 6 题。共同通过 4 题，共同失败 4 题，仅新版通过 2 题，仅基线通过 1 题。相同 11 题的短答匹配由 9 题降至 8 题。

| 留出类别 | 基线 | 新版 | 可从轨迹核实的差异 |
| --- | ---: | ---: | --- |
| 多文件限定与排除 | 1/3 | 3/3 | 两版均未读取排除文件，短答均正确。新增通过的两题在基线仅因工具状态为 `partial` 失分。 |
| 自然问法与带空格文件名 | 0/3 | 0/3 | 新版一题无工具轨迹，两题取得正文，其中一题经修订仍未匹配短答。 |
| 文件与知识库 | 3/3 | 3/3 | 两版均选中正确片段，读取并引用了文件。 |
| 换路与跨轮条件 | 1/3 | 0/3 | 基线两题换路成功，一题未启动。新版一题换路成功且短答匹配，缺少完成判定，另两题无工具轨迹。 |

新版留出六个失败的最后工具状态都是 `not_assessed`。其中三题只有规划和生成请求，适配器没有调用记录。另三题已取得正文，其中两题仅缺完成判定。[执行逻辑](../backend/app/services/agent_graph/tool_rounds.py)会校验资源声明并根据可核验目标给出完成状态。脱敏轨迹无法区分模型未声明、声明被拒或主动终止，不能把无调用归为工具执行错误。

已知题中，关闭思考时库存与装箱两题引文合规、审核通过，独立短答均不匹配。开启思考后两题通过。货单题两次均成功换路，最终审核均为 `unsupported`。单次、小样本且未固定采样，不能断言整体能力改善或把差异归因于某个改动。

四批共 162 次请求，合计输入 253,073 token，缓存命中 165,747，输出 7,239。依上述口径估算 0.11960–0.23919 元，实际扣费以账单为准。未保存请求内容、模型原文、密钥或思考文本。逐题 `checks`、失败项、阶段用量和调用顺序见各批报告。

#### 2026-12-30 十二道已知题复测

[本次复测](../backend/evals/results/auto_file_tasks/deepseek-holdout-recheck.json)使用产品 `fef440b`，调整了完整文件名识别、提示和候选文件声明缺失时的限额内纠正。沿用 `55a15de` 的十二题、顺序、评分和请求参数，使用官方 `deepseek-flash`，仅生成开启思考。题目和首轮结果已知，只跑一次，单独报告，不并入留出成绩。

**严格通过 7/12（58.3%），短答准确率 8/12（66.7%）。** 相比[首轮新版](../backend/evals/results/auto_file_tasks/deepseek-holdout-current.json)，仅 `roster` 新增严格通过，短答匹配题目相同。11 题启动且流式输出与落库内容一致，这项检查允许拒答或不完整答复。11 题读全正文并送入上下文，9 题工具完成，9 题引用合规，9 题审核通过或修订。多文件与知识库两组各通过 3/3，自然问法 1/3，故障换路组 0/3。

- `seats` 与 `dispatch` 都已读取正文。前者审核为 `unsupported`，引文和短答不合格。后者修订后引文合格，短答仍不匹配。
- `berth` 已换路读取且短答匹配，工具执行终止原因为 `completed`，但最终接受的声明为 0，完成判定为 `not_assessed`。两种状态分别反映执行结束和证据核验。
- 第 11 题 `refund` 换路读取成功后继续规划，达到规划 token 预算，工具状态为 `partial`。6 次规划和 1 次生成用完单题上限，审核不可用，整批停止。该题和未启动的 `shift` 均计失败，未补跑。

新增诊断中，终止原因 `terminal` 缺失或不在白名单内时记为 `unknown`，没有可识别纠错事件时 `repairs` 为 `[]`，最终完成事件未提供声明列表时 `accepted_requirements` 为 `null`，提供空列表时为 0。未启动题的诊断为空对象。本批没有记录计划纠错事件，无法据此评估纠错效果。单次复测也无法区分其他改动和采样波动的影响。

本批耗时 56.935 秒，规划、生成、审核分别请求 31、11、12 次，合计 54 次。输入 87,535 token，缓存命中 43,643，输出 2,827，估算 0.05607–0.11215 元。含前四批共 216 次请求，估算 0.17567–0.35134 元。

上述五批均使用旧的中止规则。留出基线和此次复测都在 `refund` 的第八次请求发送前停止整批。复测结束后才将单题限额与全批异常分开，仅做[离线回归](../backend/tests/test_auto_deepseek.py)，没有补跑、改分或重写历史报告。

#### 2026-12-30 三次同题实测

在 `729e3d3` 基础上的开发工作区测试，三轮均含当时的规划上下文调整。第二轮加入知识库检索状态、文件比较与短答提示，并在满足条件时让审核使用上一轮用户限制。第三轮沿用第二轮的题面和评分，仅为最终生成启用思考。未锁定模型采样，样本少且已知，无法把成绩变化归因到单项改动。

| 批次 | 严格通过 | 工具完成 | 检索题选对片段 | 故障后恢复 | 规划 / 生成 / 审核请求 | 输入 / 缓存命中 / 输出 token | 估算元 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [第一轮](../backend/evals/results/auto_file_tasks/deepseek-first.json) | 0/6 | 4/6 | 2/2 | 2/2 | 20 / 6 / 6 | 52,895 / 27,136 / 979 | 0.03022–0.06044 |
| [第二轮](../backend/evals/results/auto_file_tasks/deepseek-second.json) | 2/6 | 6/6 | 2/2 | 2/2 | 16 / 6 / 8 | 45,504 / 29,312 / 597 | 0.01917–0.03833 |
| [第三轮，生成时思考](../backend/evals/results/auto_file_tasks/deepseek-thinking.json) | 5/6 | 6/6 | 2/2 | 2/2 | 16 / 6 / 7 | 45,002 / 33,791 / 1,176 | 0.01659–0.03318 |

两道混合检索题第一轮均得到正确答案，但各多做四次工作区搜索，未通过工具完成检查。第二轮各读取一次文件即结束，最终数值却均错误。库存比较也出现方向错误，三个错误都通过了模型审核。第二轮仅租用筛选和仓库查询严格通过，货单题在恢复后未通过复核。第一轮未记录格式分项，无法区分当时的答案错误与格式偏差。第一、二轮之间单独复测四道非知识库题，严格通过 1/4，观察到引文外括号和多余说明，不并入任一轮。

第三轮库存比较和两道检索题均通过，租用筛选无需修订，仓库查询继续通过。货单题在工具恢复后经两次审核仍未获支持，耗用 7 次请求，未发布有效答案。六次最终生成合计输出从第二轮的 45 增至 655 token，单次最多 129。第三轮命中缓存更多且少一次审核，不能据此推断开启思考会降低费用。

另以库存比较检查跨会话续办，未启用思考。起点用脚本计划真实读取第一份文件后取消任务，随后由服务端新建会话并调用官方模型。新任务先复核已读版本，首次规划只见第一份正文且只能读取指定文件，随后补读第二份。两份文件各读一次，引文有效，答案未通过严格检查。此项共 4 次请求，输入 3,960、缓存命中 1,792、输出 55 token。它与六题独立，可通过[续办测试](../backend/tests/test_chat_handoff.py)离线核对范围和版本权限。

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

### 硅基流动三库对照

在仓库根目录使用装好后端依赖的 Python 3.11。将带 pgvector 的 PostgreSQL 的 `initdb`、`pg_ctl` 加入 PATH，以普通用户运行 [评测脚本](../backend/scripts/run_rag_siliconflow.py)。默认仅预览，离线预演命令为 `PYTHONPATH=backend python backend/scripts/run_rag_siliconflow.py --mock`。脚本在临时目录新建只监听私有 Unix socket 的数据库并执行迁移，结束后停库清理。模拟响应只验证流程。

真实调用可能计费。确认授权后通过环境安全注入 `SILICONFLOW_API_KEY`，将 `--mock` 换为 `--live`。脚本只向硅基流动发送内置合成语料和问题，不经代理、不重试，最多 27 次请求。标准输出为 JSON，失败时非零退出。不要将密钥写进命令或报告。

[实测记录](../backend/evals/results/rag_siliconflow.json)使用 `bbcfe5c` 的服务代码，嵌入为 `BAAI/bge-m3`（1024 维），重排为 `BAAI/bge-reranker-v2-m3`。三个库各一份 Markdown、六个片段，按标题分块。调用生产索引服务构建快照后在临时库直接设置活动版本，跳过上传、解析、Worker 和发布事务。调用 Chat 上下文服务，关闭双语扩展，余弦下限设为 0，保留全部 18 个候选。十个固定中英文问题各指定唯一目标片段，包含年份、修订版、方向及身份相近的干扰项。每题只计首次三库检索。

| 同一批候选的排序方式 | Top 1 | Recall@3 | MRR |
| --- | ---: | ---: | ---: |
| 按原始向量余弦跨库排序 | 7/10 | 10/10 | 0.8333 |
| 各库向量与词法 RRF 融合后按 A、B、C 交错 | 2/10 | 7/10 | 0.4643 |
| 统一精排后的实际来源顺序 | 9/10 | 10/10 | 0.9500 |

MRR 取目标名次倒数的均值，缺失记零。交错顺序偏向先列出的库，结果不能单独归因于 RRF。精排后仍把访客借阅规则 C3 排在学生规则 A3 前。本组只检查小样本排序与调用边界，未检验大库候选截断、拒答或最终回答。

三次建库嵌入、十二次问题嵌入和十二次精排均返回 HTTP 200，无通道或精排降级。首题按单库、三库、下一轮三库各执行一次，每轮各一次问题嵌入和精排，候选分别为 6、18、18。三库索引构建共 1524.9 毫秒。计分十题的检索耗时中位数为 729.2 毫秒，问题嵌入与精排 HTTP 耗时中位数分别为 214.9 和约 359.7 毫秒。

### SQuAD 公开四库检索与回答

[Stanford SQuAD](https://rajpurkar.github.io/SQuAD-explorer/) 由 Rajpurkar 等人基于 Wikipedia 文章收集英文问答，见[论文](https://aclanthology.org/D16-1264/)。使用 [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) 发布的 [v1.1 开发集](https://rajpurkar.github.io/SQuAD-explorer/dataset/dev-v1.1.json)。[上游仓库](https://github.com/rajpurkar/SQuAD-explorer)自 2023 年 10 月后未再推送，本次仅读取[固定版本的静态数据](https://raw.githubusercontent.com/rajpurkar/SQuAD-explorer/240e165ab706d95bd4323653bb92421f446208cf/dataset/dev-v1.1.json)，与官网文件逐字节相同。未执行上游代码。按[建库和抽样清单](../backend/evals/public/rag.json)选取四个领域，每库三篇文章，全部段落按原顺序加 Markdown 标题标记，每段一个块。先固定每篇五个不同段落和每段一道原题，共 60 题。题面及答案标注不写入索引。报告中段号从零起，名次从一起，未召回记零并保留分母。

[检索脚本](../backend/scripts/public_rag.py)在私有 Unix socket 临时 PostgreSQL 中使用生产索引服务逐篇创建并激活快照，跳过上传、解析和发布事务。硅基流动 `BAAI/bge-m3` 嵌入每批最多八段，每题跨库共享一次查询嵌入。关闭双语扩展和证据覆盖裁剪，余弦下限设为零。每库对 pgvector 与 BM25 结果做 RRF 融合，取前十。上下文服务按历史、科学、地理、技术轮流取同名次候选，再用 `BAAI/bge-reranker-v2-m3` 对同一批 40 段统一排序。每库最多交付五段，总预算三万字符。

下表使用 `ba0b0ae` 的[原检索报告](../backend/evals/results/public/rag.json)和固定其前五段后的[第三版回答报告](../backend/evals/results/public/rag_answer.json)。每个领域 15 题。库内首位指金标在所属库的混合排序中排第一，对应交错名次 1–4。跨库前五按统一精排计算。

| 领域 | 段数 | 进入候选池 | 库内首位 | 跨库首位 | 跨库前五 | 完全匹配 | 词元 F1 | 引用金标段 | 严格通过 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 历史 | 138 | 14 | 9 | 12 | 14 | 13 | 90.81% | 14 | 13 |
| 自然科学 | 112 | 15 | 14 | 15 | 15 | 13 | 86.67% | 15 | 13 |
| 地理 | 142 | 15 | 14 | 13 | 14 | 11 | 83.49% | 14 | 11 |
| 技术 | 126 | 15 | 14 | 12 | 15 | 12 | 91.71% | 14 | 11 |
| 总计 | 518 | 59 | 51 | 52 | 58 | 49 | 88.17% | 57 | 48 |

交错顺序与统一精排的 Recall@5 分别为 53/60 和 58/60，MRR 为 0.42106 和 0.91905。交错首位固定取自历史库，9/60 到 52/60 的差距包含库顺序偏差，不能据此估算精排相对纯向量搜索的收益。完整交付来源覆盖 59/60。`French_and_Indian_War/9` 未进候选池，`Southern_California/17` 从第三降至第七。

[独立性能复测](../backend/evals/results/public/rag_performance.json)仅测检索。两次各 70 次建库、60 次查询嵌入和 60 次精排全部成功，无降级。金标各阶段名次不变，但前五段顺序完全相同的有 55/60 题，忽略顺序后有 57/60 题，逐位置相同 291/300。单题检索 P50/P95 从 1155.1/1639.9 毫秒变为 1168.05/1421.9 毫秒，单轮网络实测无法归因。

另在同一临时 PostgreSQL 上用 `public_rag.query` 模拟 HTTP，逐题交替新旧执行顺序，仅将 `KnowledgeContextService` 与 `0592166` 版本对照。每题 40 个候选顺序和前五共 300 段证据均一致。每题构造 `FrozenReadSettings` 从 5 次减至 2 次，P50/P95 从 257.55/300.9 毫秒变为 251.8/291.4 毫秒。

[回答脚本](../backend/scripts/public_rag_answer.py)按原检索报告的最终来源顺序重建每题前五段。三版提示均用相同的 300 段原文，未使用性能复测结果。官方 `deepseek-flash` 每版每题一次，关闭思考，温度 0.7，JSON 模式，最多输出 1024 tokens。对短答转小写，去英文标点和冠词，合并空白，完全匹配和词元 F1 各取全部参考答案中的最高值，空答记零。严格通过还须引用金标段、无非法引用、JSON 可解析、正常结束且有用量。

| 提示 | 完全匹配 | 词元 F1 | 严格通过 |
| --- | ---: | ---: | ---: |
| 原版 | 39/60 | 76.15% | 39/60 |
| 第一版 | 32/60 | 70.17% | 32/60 |
| 第二版 | 30/60 | 67.03% | 29/60 |
| 第三版 | 49/60 | 88.17% | 48/60 |

第三版用 `build_answer_messages(extractive=True)`，先选引用再抽取英文连续片段。59 个非空回答均可在所引段落中逐字找到，59 个引用均合法，仍有 10 个非空回答未完全匹配。另有 1 题空答。60 次调用均正常结束并返回用量，输入 67886、输出 1104 tokens，中位数 438 毫秒。提示在同一开发集上选择。普通聊天有独立的中文证据核对提示，不能套用这里的成绩。此子集只含可回答题，无法评估拒答，字符串评分也会漏掉同义表达。

**本轮工作树复测。** 沿用同一公开缓存、题号、模型、第三版提示和单题预算。[四库重建与检索](../backend/evals/results/public/rag_retrieval.json)使用隔离 PostgreSQL。硅基流动 70 次建库嵌入、60 次查询嵌入和 60 次重排全部成功，无降级。精排首位 52/60、前五 58/60、MRR 0.91905 与原报告一致。检索中位数 1,161.1 毫秒，P95 为 1,318.4 毫秒。57 题前五排序逐位相同，按报告从 1 起计的第 1、49、56 题有变化。

[按本轮前五段作答](../backend/evals/results/public/rag_extractive.json)的 60 次官方请求均正常结束且返回用量。完全匹配 48/60，词元 F1 为 87.29%，引用金标 57/60，严格通过 47/60，上一组为 48/60。59 条引用全部合法。第 36 题金标仍排第 7，未进入前五，模型输出 9 token 后正常结束，JSON 可解析但答案为空、无引用，不能据此判断拒答意图。第 21、54 题从通过变为未通过，分别多取上下文和只部分匹配。第 31 题改为完全匹配且引对金标。这三题的前五排序均未变化，金标均排第一，得失无法归因于前五排序变化。两组都是同一题本的单次运行。

在仓库根目录用 Python 3.11 和后端依赖运行。沿用三库对照的 PostgreSQL 和 pgvector 要求。先下载数据，再离线预演。回答预演读取仓库内的真实检索报告，不依赖新建数据库。

```bash
export APP_ENV=test PYTHON_DOTENV_DISABLED=1 PYTHONPATH="$PWD:backend"
mkdir -p .runtime
curl -fsSL "$(python -c 'import json; print(json.load(open("backend/evals/public/rag.json"))["url"])')" -o .runtime/public-rag-pinned.json
python backend/scripts/public_rag.py --mock .runtime/public-rag-pinned.json > .runtime/rag-mock.json
python backend/scripts/public_rag_answer.py --mock > .runtime/answer-mock.json
```

真实运行会计费，先核对外发内容和调用额度。以下 Bash 变量只存放受保护的凭据文件路径。两步可以单独运行，均禁用代理和重试。检索最多 190 次，回答最多 60 次。对新检索结果作答时，用 `--retrieval` 指向核查后的新报告。省略该参数时使用仓库实测记录 `backend/evals/results/public/rag.json`。可选的 `.runtime/public-rag-evidence.json` 仅用于核对本批交付原文，存在时须与该报告配套，不能提交。每次真实回答新建 `.runtime/public-rag-answer-progress.jsonl`，如已存在，先核对是否已付费执行过，避免重复调用。

```bash
# 用仓库原检索报告复测回答，确保没有其他批次的本地证据文件
python backend/scripts/public_rag_answer.py --live --key-fd 3 3< <(cat "$DEEPSEEK_KEY_FILE") > .runtime/answer-live.json
# 单独复测检索性能
python backend/scripts/public_rag.py --live --key-file "$SILICONFLOW_KEY_FILE" --evidence .runtime/public-rag-evidence.json > .runtime/rag-live.json
```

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

### 规划窗口能否保留上轮纠正

在仓库根目录运行[规划诊断](../scripts/evaluate_planner_deepseek.py)。它走普通和 Auto 两套规划消息构造，默认只在本地测量输入。每题包含一轮用户条件与助手回复、一条本期清单和三条过期清点记录。详情查询是虚构的，脚本不会执行工具。

```bash
APP_ENV=test backend/.venv/bin/python scripts/evaluate_planner_deepseek.py
```

先看 `requests` 是否为 0，再逐题核对 `estimated_input + 128 <= window`。128 是统一留给输出的 token 数。`evidence` 表示本期清单完整保留，`history` 表示上一轮两条消息都保留。只剩半轮、遗漏当前问题或超出预算时脚本报错。

| 合成任务 | 规划方式 | 窗口边界 | 预期输入 |
|---|---|---|---|
| 器材租赁 | 普通 | 距装下全部内容差一个 token | 保留本期清单和整轮条件 |
| 参观预约 | Auto | 只放观察结果时恰好用完输入预算 | 保留本期清单和整轮条件 |
| 纸品采购 | Auto | 观察结果本身超出输入预算 | 保留本期清单和整轮条件 |
| 书架选择 | 普通 | 全部内容恰好放下 | 无需舍弃上轮或清单 |
| 线路详情 | Auto | 上轮本身过长 | 保留清单，舍弃整轮并请求澄清 |

比较改动前后的输入时，在 `c2f7ca5` 的独立仓库副本中放入同一份评测脚本，两边各运行一次。保持题目和预算一致。表中边界以这两套提示模板和 `cl100k_base` 估算为准，更新系统提示或分词器后需重新核对。

**加 `--deepseek` 会计费。** 为进程安全提供 `DEEPSEEK_API_KEY`。每版固定五次官方 `deepseek-flash` 请求，不重试。采用非思考、非流式 JSON，温度 0、top_p 为 1。此处统一采样参数，只比较规划输入，未覆盖原生工具调用或真实执行。

前四题的 `correct` 要求上轮和清单完整，且只规划一次指定工具、编号准确。历史丢失时猜中编号也不得分。线路题单独检查是否明确返回 `clarify` 且没有调用。`invalid` 表示 JSON、规划字段或调用约束未通过严格核对。单轮结果不能代表稳定成功率。费用按 `usage` 中的官方输入、缓存命中与输出 token 估算，`estimated_input` 仅用于窗口检查，跨批缓存差异也会影响费用。

### 普通聊天遇到空答时的补试

从仓库根目录运行[流式诊断](../scripts/evaluate_chat_deepseek.py)。默认使用临时 SQLite、真实 Worker 和模拟 HTTP 流，不联网。两题的 `answer_matches` 均应为真，流式正文应与任务、消息记录一致。错答或结算不一致时脚本以非零状态退出。

```bash
APP_ENV=test backend/.venv/bin/python scripts/evaluate_chat_deepseek.py
```

**加 `--deepseek` 会计费。** 通过进程环境安全提供 `DEEPSEEK_API_KEY`。脚本只向官方接口发送固定合成请求，禁用重定向和 SDK 重试。算术题直接生成答案。库存题在外部上下文入口模拟一次清点，首次生成在 HTTP 层注入没有正文的 `stop` 和模拟用量，补试时才向模型请求答案。

| 预期行为 | 生成尝试 `model_attempts` | 模拟工具 `tool_calls` | 实际 API 请求（离线 / 付费） | `provider_retry` 次数 | `done` 次数 |
|---|---:|---:|---:|---:|---:|
| 算术题 | 1 | 0 | 0 / 1 | 0 | 1 |
| 库存题 | 2 | 1 | 0 / 1 | 1 | 1 |

脚本核对每题只有一个 `provider_finish` 和一个 `done`。库存题的 `provider_retry` 原因应为 `empty_response`，输出中的 `retries` 记录补试次数。Worker 用量包含两次尝试，模拟注入不计入实际请求或费用。

离线时 `requests` 应为 0，每题的 `usage` 和总计 `estimated_cny` 均为 null。付费时 `requests` 应为 2，核对每题 `usage` 中的输入、缓存命中及输出 token，再按[官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)核对 `estimated_cny` 的人民币估算区间。此诊断无法估算真实空答率或证明外部写操作的幂等性。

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
