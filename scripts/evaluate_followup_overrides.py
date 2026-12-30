"""用已脱敏的三条固定草稿复测本次条件。默认只模拟八道新题，不重新提炼。"""

import argparse
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

from scripts.evaluate_followup_deepseek import OfficialFlash, cost_range
from scripts.evaluate_followup_learning import counts, prepare, sample, task_cases
from scripts.followup_experiment import OWNER, isolated_workspace


def evaluate_fixed(provider=None, *, include_original=False):
    data = ROOT / "backend/evals"
    profiles = json.loads((data / "personal_followup_preferences_v1.json").read_text(encoding="utf-8"))["profiles"]
    extra = json.loads((data / "personal_followup_overrides_v1.json").read_text(encoding="utf-8"))["cases"]
    saved = json.loads((data / "results/personal_followup_suggested_v1.json").read_text(encoding="utf-8"))
    drafts = {d["case"]: d["condition"] for d in saved["suggestions"] if d["status"] == "suggested"}
    groups = ["original", "additional"] if include_original else ["additional"]
    results = {}
    with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=OWNER, AIWS_PERSONAL_FOLLOWUP="1",
                    AIWS_PERSONAL_FOLLOWUP_LEARNING="1"):
        for group in groups:
            rows = []
            for profile in profiles:
                fixed = dict(profile, condition=drafts[profile["id"]])
                cases = profile["cases"] if group == "original" else [x for x in extra if x["profile"] == profile["id"]]
                with isolated_workspace(provider) as sessions:
                    project, rid, selected = prepare(sessions, provider, fixed)
                    for item in cases:
                        case = dict(fixed, cases=[item], criteria=item.get("criteria", profile["criteria"]))
                        name, view, required = next(task_cases(case))
                        rows.append(sample(sessions, project, rid, selected, bool(provider), name, True, 1, None,
                                           provider, view=view, required=required, correction=profile["history"][0][1]))
            attempts = [attempt for row in rows for attempt in row["attempts"]]
            results[group] = dict(counts=counts(rows), estimated_cny=cost_range(attempts), rows=rows)
    return dict(mode="live" if provider else "simulated", groups=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-original", action="store_true", help="先执行原题中已启用方法的十二个任务")
    parser.add_argument("--deepseek", action="store_true", help="显式确认调用官方付费接口")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        provider = OfficialFlash(os.environ.get("DEEPSEEK_API_KEY")) if args.deepseek else None
        report = evaluate_fixed(provider, include_original=args.include_original)
        print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), file=output)
    for group, result in report["groups"].items():
        print(group, result["counts"], result["estimated_cny"])
