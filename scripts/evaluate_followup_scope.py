"""只评估已选纠正的提炼，不保存、启用或执行下游计划。默认免费模拟。"""

import argparse
import json
import os
from pathlib import Path
import sys

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "backend")]

from scripts.evaluate_followup import DATASET
from scripts.evaluate_followup_deepseek import OfficialFlash, cost_range
from scripts.evaluate_followup_learning import propose


def cases(*, multi=False):
    def read(name):
        path = DATASET.with_name(f"personal_followup_{name}_v1.json")
        return json.loads(path.read_text(encoding="utf-8"))

    if not multi:
        for profile in read("preferences")["profiles"]:
            yield profile["id"], [text for _, text in profile["history"]]
    for name in (("scope_multi",) if multi else ("suggestions", "scope")):
        for case in read(name)["cases"]:
            yield case["id"], case["criteria"]


def evaluate(provider=None, *, multi=False):
    """预期动作及人工复核标准只用于离线评阅，脚本不按文本匹配猜测语义。"""
    rows = []
    for name, criteria in cases(multi=multi):
        rows.append(dict(case=name, **propose(criteria, provider)))
    return dict(mode="live" if provider else "simulated", rows=rows,
                requests=sum(row["requests"] for row in rows), estimated_cny=cost_range(rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deepseek", action="store_true", help="显式确认调用官方付费接口，每组至多一次")
    parser.add_argument("--multi", action="store_true", help="单独评估每组三至八条的六组纠正")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        provider = OfficialFlash(os.environ.get("DEEPSEEK_API_KEY"), limit=6 if args.multi else 25) if args.deepseek else None
        result = evaluate(provider, multi=args.multi)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2), file=output)
    print(result["mode"], len(result["rows"]), result["requests"], result["estimated_cny"])
