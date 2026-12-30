"""在全新任务上配对检查启用个人方法前后的纠正数和漏报，仅使用隔离合成材料。"""

import argparse
import json
import os
from pathlib import Path
import sys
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


def prepare(sessions, provider=None):
    """仅来源两条用固定模拟答复。跨计划提交真实 revise 后，主动预览和保存，目标检查另行授权。"""
    arm = ScheduledArm(sessions, "C", False, provider)
    arm.start_track()
    sources = []
    for name, criteria in (("松林编辑器", "只看稳定版"), ("南风编辑器", "只看正式版")):
        view = task(name, "1.2 测试版")
        create(arm, view)
        if arm.execute(view, lambda: [])["actual"] != "notify":
            raise RuntimeError("未能构造合成反馈来源")
        sources.append(correct(arm, criteria))
    preview = manage(arm, "preview", sources=sources)
    saved = manage(arm, "save", sources=sources, selection=preview["selection"])
    if saved["method_release_id"] or saved["methods"][0]["in_use"]:
        raise RuntimeError("方法在用户选择前已生效")
    method, = saved["methods"]
    if method["selection"]["scope"] != "stable":
        raise RuntimeError("合成反馈未提炼出共同要求")
    selected = [next(option["text"] for option in method["options"][field] if option["key"] == choice)
                for field, choice in method["selection"].items()]
    return arm.project, method["release_id"], selected


def sample(sessions, project, release_id, selected, live, case, enabled, number, answers, provider=None):
    arm = ScheduledArm(sessions, "C", live, provider)
    arm.project = project
    view = CASES[case]
    create(arm, view)
    if enabled:
        manage(arm, "enable", release_id=release_id)
    result = arm.execute(view, lambda: [])
    method_present = None
    if result["requests"]:
        payload = dict(arm.last_input)
        method = payload.pop("method", None)
        method_present = bool(method)
        if method_present != enabled or (enabled and not all(text in method for text in selected)):
            raise RuntimeError("实际模型输入与方法授权不一致")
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
    required = case != "candidate"
    notified = result["actual"] == "notify"
    cited = result["citations"] == ["note"]
    corrected = False
    if notified and not required:
        correct(arm, "只看稳定版")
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


def evaluate(live=False, answers=None, provider=None):
    rows = []
    if answers:
        answers.parent.mkdir(parents=True, exist_ok=True)
        answers.touch(mode=0o600, exist_ok=False)
    if live and not provider:
        warmup()
    with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=OWNER, AIWS_PERSONAL_FOLLOWUP="1",
                    AIWS_PERSONAL_FOLLOWUP_LEARNING="1", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1"):
        for number in range(1, 4):
            with isolated_workspace(provider) as sessions:
                project, rid, selected = prepare(sessions, provider)
                for index, case in enumerate(CASES):
                    order = (False, True) if (number + index) % 2 else (True, False)
                    for enabled in order:
                        result = sample(sessions, project, rid, selected, live, case, enabled, number, answers, provider)
                        rows.append(dict(round=number, **result))
    arms = {name: counts([r for r in rows if r["enabled"] == enabled])
            for name, enabled in (("without", False), ("with", True))}
    return dict(mode="live" if live else "simulated", rounds=3, model=provider.model if provider else MODEL if live else None,
                max_tokens=provider.output_limit if provider else MAX_TOKENS, context_window=CONTEXT,
                warmup_requests=int(live and not provider),
                sampling="provider_defaults", thinking=False, synthetic_feedback_per_round=2, counts=arms, rows=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="真实调用仅使用本机专用 Ollama 服务")
    parser.add_argument("--output", type=Path, required=True, help="新建文件，保留此前结果")
    parser.add_argument("--answers", type=Path, help="可选的本地合成任务原始答复，不含推理")
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        report = evaluate(args.live, args.answers)
        print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), file=stream)
        print(json.dumps(report["counts"], ensure_ascii=False))
