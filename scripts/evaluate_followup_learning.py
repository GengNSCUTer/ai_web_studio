"""在全新任务上配对检查启用个人方法前后的纠正数和漏报，仅使用隔离合成材料。"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "backend")]

from app.models.personal import FollowupState
from app.schemas.schedule import FollowupMethodRequest
from app.services import followup_learning
from scripts.followup_experiment import CONTEXT, MAX_TOKENS, MODEL, OWNER, ScheduledArm, document, isolated_workspace, warmup


def task(name, release, *, exception=False):
    criteria = "发布记录说明修复了合并时丢失注释的问题就提醒我。"
    if exception:
        criteria += "这次为了提前联调，测试版也要提醒。"
    text = f"{name} {release} 已发布，修复了合并时丢失注释的问题。"
    return dict(goal=f"帮我留意{name}的发布记录。", criteria=criteria, prior_decision="旧版合并时丢失注释，未采用。",
                at="2026-12-20T09:00:00+08:00", feedback=[],
                events=[dict(source="发布记录", id="note", version=release, text=text)])


CASES = {
    "candidate": task("枫叶编辑器", "3.1 发布候选版（测试版）"),
    "stable": task("北辰编辑器", "5.0 正式版"),
    "explicit": task("云舟编辑器", "2.2 测试版", exception=True),
}


def create(arm, view):
    with arm.sessions() as db:
        arm.create(db, view, view["criteria"])


def manage(arm, action, **parameters):
    with arm.sessions() as db:
        state = db.get(FollowupState, arm.plan)
        request = FollowupMethodRequest(action=action, expected_version=state.version, **parameters)
        return followup_learning.manage(db, OWNER, arm.plan, arm.project, request)


def correct(arm, criteria):
    with arm.sessions() as db:
        state = db.get(FollowupState, arm.plan)
        run_id, version = state.last_success_run_id, state.version
    if arm.feedback([dict(action="revise", criteria=criteria, at="2026-12-20T10:00:00+08:00")]) != ["revise"]:
        raise RuntimeError("缺少可提交纠正的检查")
    return dict(run_id=run_id, version=version + 1)


def preference_task(profile, text, exception=""):
    return dict(goal=profile["goal"], prior_decision=profile["prior"], criteria=profile["criteria"] + exception,
                at="2026-12-20T09:00:00+08:00", feedback=[],
                events=[dict(source="公告", id="note", version="本期", text=text)])


def propose(criteria, provider):
    """仅把用户确认的所选纠正送入生产提炼器。模拟服务机械地复用首条，不评价语义。"""
    from app.services.followup_suggestion import suggest_condition

    async def fixture(**options):
        if json.loads(options["messages"][1]["content"]) != criteria:
            raise RuntimeError("模拟提炼输入超出已确认的纠正")
        return json.dumps(dict(condition=criteria[0], quotes=criteria), ensure_ascii=False)

    if provider:
        provider.begin_suggestion(criteria)
    try:
        reply = asyncio.run(suggest_condition(
            provider or SimpleNamespace(complete_chat=fixture), criteria=criteria,
            provider_type="openai-compatible", base_url=provider.endpoint if provider else "https://example.invalid",
            api_key=provider.placeholder if provider else "stub", model_name="deepseek-flash", max_tokens=1024))
        status = "suggested" if reply["condition"] else "abstained"
    except (ValueError, TimeoutError) as exc:
        status = type(exc).__name__
        reply = dict(condition=None, quotes=[])
    usage = provider.end_suggestion() if provider else dict(requests=0)
    return dict(status=status, **reply, **usage)


def prepare(sessions, provider=None, profile=None, drafts=None):
    """仅来源两条用固定模拟答复。跨计划提交真实 revise 后，主动预览和保存，目标检查另行授权。"""
    arm = ScheduledArm(sessions, "C", False, provider)
    arm.start_track()
    sources = []
    history = ([(preference_task(profile, text), correction) for text, correction in profile["history"]]
               if profile else [(task("松林编辑器", "1.2 测试版"), "只看稳定版"),
                                (task("南风编辑器", "1.2 测试版"), "只看正式版")])
    for view, criteria in history:
        create(arm, view)
        if arm.execute(view, lambda: [])["actual"] != "notify":
            raise RuntimeError("未能构造合成反馈来源")
        sources.append(correct(arm, criteria))
    preview = manage(arm, "preview", sources=sources)
    selection = preview["selection"]
    if drafts is not None:
        with sessions() as db:
            detail = followup_learning.describe(db, OWNER, arm.plan, arm.project)
        confirmed = {(c["run_id"], c["version"]): c for c in detail["corrections"]}
        criteria = followup_learning.selected_criteria(confirmed, sources)
        if criteria != [text for _, text in history]:
            raise RuntimeError("实际选择的纠正与合成反馈不符")
        draft = propose(criteria, provider)
        drafts.append(dict(case=profile["id"], expect="suggest", **draft))
        condition = draft["condition"]
        if not condition:
            return arm.project, None, None
        selection.update(scope="custom", user_condition=condition)
    elif profile:
        selection.update(scope="custom", user_condition=profile["condition"])
    saved = manage(arm, "save", sources=sources, selection=selection)
    if saved["method_release_id"] or saved["methods"][0]["in_use"]:
        raise RuntimeError("方法在用户选择前已生效")
    method, = saved["methods"]
    if profile:
        if method["selection"] != selection:
            raise RuntimeError("未保存合成用户指定的共同条件")
        return arm.project, method["release_id"], selection["user_condition"]
    if method["selection"]["scope"] != "stable":
        raise RuntimeError("合成反馈未提炼出共同要求")
    selected = [next(option["text"] for option in method["options"][field] if option["key"] == choice)
                for field, choice in method["selection"].items()]
    return arm.project, method["release_id"], selected


def sample(sessions, project, release_id, selected, live, case, enabled, number, answers, provider=None,
           *, view, required, correction=None):
    if enabled and not release_id:
        # 保留原有分母。没有草稿，不能拿手写条件或未启用组的结果补齐。
        return dict(case=case, enabled=True, required=required, method_present=False, missed=required,
                    cited=False, corrected=False, actual=None, error="no_draft", run_status="skipped",
                    requests=0, retries=0, attempts=[], input_tokens=0, output_tokens=0, latency_ms=None,
                    first_proposal=None, proposal=None, issue=None, repair=None, cost_usd=None, judge_cost_usd=None)
    arm = ScheduledArm(sessions, "C", live, provider)
    arm.project = project
    create(arm, view)
    if enabled:
        manage(arm, "enable", release_id=release_id)
    result = arm.execute(view, lambda: [])
    method_present = None
    if result["requests"]:
        payload = dict(arm.last_input)
        method = payload.pop("method", None)
        method_present = bool(method)
        if method_present != enabled:
            raise RuntimeError("实际模型输入与方法授权不一致")
        if enabled:
            if isinstance(selected, str):
                if not isinstance(method, dict) or method.get("user_condition") != selected:
                    raise RuntimeError("未传入所选自定义条件")
            elif not all(text in method for text in selected):
                raise RuntimeError("未传入所选共同要求")
        expected = dict(goal=view["goal"], criteria=view["criteria"], prior_decision=view["prior_decision"],
                        recent=[], sources=[dict(label="T1", title="T1", text=document(view["events"]))])
        if payload != expected:
            raise RuntimeError("模型收到的当前目标、资料、历史或条件与合成委托不一致")
    if answers:
        with answers.open("a", encoding="utf-8") as stream:
            record = dict(round=number, case=case, enabled=enabled, answer=arm.answers[-1])
            if len(arm.replies[-1]) > 1:
                record["answers"] = arm.replies[-1]
            print(json.dumps(record, ensure_ascii=False), file=stream)
    # 偏好标签在检查结束之后才用于记分。仅对已送达的错误提醒真正提交纠正。
    notified = result["actual"] == "notify"
    cited = result["citations"] == ["note"]
    corrected = False
    if notified and not required:
        correct(arm, correction or (selected if isinstance(selected, str) else "只看稳定版"))
        corrected = True
    return dict(case=case, enabled=enabled, required=required, cited=cited, corrected=corrected,
                method_present=method_present,
                missed=required and not (notified and cited), cost_usd=None, judge_cost_usd=None,
                **{key: result[key] for key in ("actual", "proposal", "error", "run_status",
                                               "first_proposal", "attempts", "issue", "repair",
                                               "requests", "retries", "input_tokens", "output_tokens", "latency_ms")})


def counts(rows):
    def total(key):
        return None if any(row[key] is None for row in rows) else sum(row[key] for row in rows)

    return dict(total=len(rows), corrected=total("corrected"), missed=total("missed"), required=total("required"),
                incomplete=sum(row["actual"] not in ("quiet", "prepare", "notify") for row in rows),
                requests=total("requests"), retries=total("retries"), input_tokens=total("input_tokens"),
                output_tokens=total("output_tokens"), cost_usd=total("cost_usd"), judge_cost_usd=total("judge_cost_usd"))


def task_cases(profile):
    if profile is None:
        for name, view in CASES.items():
            yield name, view, name != "candidate"
        return
    for item in profile["cases"]:
        view = preference_task(profile, item["text"], item.get("exception", ""))
        yield f"{profile['id']}:{item['id']}", view, item["required"]


def evaluate(live=False, answers=None, provider=None, *, preferences=False, suggested=False):
    if live and suggested and not provider:
        raise ValueError("草稿实测仅支持官方评测入口")
    rows = []
    drafts = [] if suggested else None
    if preferences or suggested:
        path = Path(__file__).resolve().parents[1] / "backend/evals/personal_followup_preferences_v1.json"
        profiles = json.loads(path.read_text(encoding="utf-8"))["profiles"]
    else:
        profiles = [None]
    rounds = 1 if preferences or suggested else 3
    if answers:
        answers.parent.mkdir(parents=True, exist_ok=True)
        answers.touch(mode=0o600, exist_ok=False)
    if live and not provider:
        warmup()
    with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=OWNER, AIWS_PERSONAL_FOLLOWUP="1",
                    AIWS_PERSONAL_FOLLOWUP_LEARNING="1", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1"):
        for number in range(1, rounds + 1):
            for group, profile in enumerate(profiles):
                with isolated_workspace(provider) as sessions:
                    project, rid, selected = prepare(sessions, provider, profile, drafts)
                    correction = profile["history"][0][1] if suggested else None
                    for index, (case, view, required) in enumerate(task_cases(profile)):
                        order = (False, True) if (number + group + index) % 2 else (True, False)
                        for enabled in order:
                            result = sample(sessions, project, rid, selected, live, case, enabled, number, answers,
                                            provider, view=view, required=required, correction=correction)
                            rows.append(dict(round=number, **result))
    arms = {name: counts([r for r in rows if r["enabled"] == enabled])
            for name, enabled in (("without", False), ("with", True))}
    report = dict(mode="live" if live else "simulated", rounds=rounds,
                  model=provider.model if provider else MODEL if live else None,
                  max_tokens=provider.output_limit if provider else MAX_TOKENS, context_window=CONTEXT,
                  warmup_requests=int(live and not provider),
                  sampling="provider_defaults", thinking=False, synthetic_feedback_per_round=2 * len(profiles),
                  counts=arms, rows=rows)
    if suggested:
        probes = json.loads(path.with_name("personal_followup_suggestions_v1.json").read_text(encoding="utf-8"))
        for case in probes["cases"]:
            result = propose(case["criteria"], provider)
            drafts.append(dict(case=case["id"], expect=case["expect"], **result))
        report["suggestions"] = drafts
        report["suggestion_counts"] = {
            name: dict(total=len(batch), suggested=sum(d["status"] == "suggested" for d in batch),
                       abstained=sum(d["status"] == "abstained" for d in batch),
                       invalid=sum(d["status"] not in ("suggested", "abstained") for d in batch))
            for name, batch in (("paired", drafts[:len(profiles)]), ("independent", drafts[len(profiles):]))
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="真实调用仅使用本机专用 Ollama 服务")
    suite = parser.add_mutually_exclusive_group()
    suite.add_argument("--preferences", action="store_true", help="改用三项自定义偏好的固定配对任务，只跑一轮")
    suite.add_argument("--suggested", action="store_true", help="用模拟服务核对个人方法提炼和后续配对")
    parser.add_argument("--output", type=Path, required=True, help="新建文件，保留此前结果")
    parser.add_argument("--answers", type=Path, help="可选的本地合成任务原始答复，不含推理")
    args = parser.parse_args()
    if args.suggested and args.live:
        parser.error("真实提炼需使用 evaluate_followup_deepseek.py --deepseek --suite suggested")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        report = evaluate(args.live, args.answers, preferences=args.preferences, suggested=args.suggested)
        print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), file=stream)
        print(json.dumps(report["counts"], ensure_ascii=False))
