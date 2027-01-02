"""离线核对 400 个 Agent 样本。只读题本和显式指定的报告，绝不启动评测。"""

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

EVALS = ROOT / "backend/evals"
GROUPS = {"workspace": (80, 20), "workflows": (104, 26), "bfcl": (64, 16),
          "memory": (48, 12), "auto": (18, 6), "personal": (4, 2)}
BFCL = ("simple_python", "multiple", "parallel", "parallel_multiple", "irrelevance")
MEMORY = ("knowledge-update", "multi-session", "single-session-user", "temporal-reasoning")
PUBLIC = {
    "bfcl": dict(source="https://github.com/ShishirPatil/gorilla", license="Apache-2.0", version="BFCL_v4",
                 revision="6ea57973c7a6097fd7c5915698c54c17c5b1b6c8"),
    "memory": dict(source="https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned", license="MIT",
                   revision="98d7416c24c778c2fee6e6f3006e7a073259d48f", file="longmemeval_oracle.json", seed=20261231),
}
TEST_ENV = "APP_ENV=test PYTHON_DOTENV_DISABLED=1 PYTHONPATH=backend "
PERSONAL = {"dev": "personal_followup_v1.json", "test": "personal_followup_transfer_v1.json"}


def read(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError(f"{path.name} 存在重复键")
        return obj

    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def index(rows):
    result = {}
    for row in rows:
        key = row["id"]
        if not isinstance(key, str) or not key.strip() or key != key.strip() or key in result:
            raise ValueError("题号为空或重复")
        result[key] = row
    return result


def public_rows(group, manifest):
    if {k: v for k, v in manifest.items() if k != "rows"} != PUBLIC[group]:
        raise ValueError(f"{group} 来源、许可或版本不符")
    rows = manifest["rows"]
    index(rows)
    if any(set(r) - {"cohort"} != {"id", "title", "category", "split"} or not r["title"].strip() for r in rows):
        raise ValueError(f"{group} 题目字段不符")
    if group == "bfcl":
        if any(not r["id"].startswith(r["category"] + "_") for r in rows):
            raise ValueError("BFCL 题号与类型不符")
        quotas = {c: (4, 2) if c == "parallel_multiple" else (5, 1) for c in BFCL}
    else:
        quotas = dict.fromkeys(MEMORY, (8, 2))
    expected = {(c, s, "original"): n for c, sizes in quotas.items() for s, n in zip(("dev", "test"), sizes)}
    extra = BFCL if group == "bfcl" else ("multi-session", "temporal-reasoning")
    for c in extra:
        expected[c, "dev", "added"] = 8
        expected[c, "test", "added"] = 2
    if Counter((r["category"], r["split"], r.get("cohort", "original")) for r in rows) != expected:
        raise ValueError(f"{group} 题型、批次或拆分数量不符")
    return rows


def catalog():
    from scripts.evaluate_agent_tasks import validate_dataset
    from scripts.public_workflows import validate
    from scripts.evaluate_followup import _read_step

    data = {"workspace": read(EVALS / "workspace.json"), "auto": read(EVALS / "auto.json"),
            "personal": {s: read(EVALS / name) for s, name in PERSONAL.items()}}
    for name in ("workflows", "bfcl", "memory"):
        data[name] = read(EVALS / "public" / f"{name}.json")
    rows = []

    def add(group, item, category, runner, score, entry, *, source=None):
        # 只导出可公开的说明和定位字段。原始问题、环境、凭据和预期答案均不进入清单。
        rows.append(dict(group=group, cohort=item.get("cohort", "original"), id=item["id"], split=item["split"], title=item["title"],
                         category=category, source=source or group, source_id=str(item.get("source_id", item["id"])),
                         runner=runner, score=score, entry=entry))

    if validate_dataset(data["workspace"]):
        raise ValueError("工作区题本校验失败")
    for r in data["workspace"]["cases"]:
        add("workspace", r, r["category"], r["runner"], "按业务检查项判完整交付，部分和跳过不算通过",
            "python scripts/evaluate_agent_tasks.py --validate")

    wf = data["workflows"]
    validate(wf)
    for r in wf["rows"]:
        source = wf["sources"][r["source"]]
        domain, _, task_id = r["source_id"].partition("/")
        values = dict(source_id=r["source_id"], domain=domain, task_id=task_id)
        add("workflows", r, r["source"], source["runner"].format(**values),
            r["check"] + " · " + source["score"].format(**values),
            f'python -m scripts.public_workflows --id {r["id"]}', source=r["source"])

    for group in PUBLIC:
        for r in public_rows(group, data[group]):
            score = ("首步工具、调用次数、参数或不调用是否匹配，不执行工具" if group == "bfcl"
                     else "全部目标证据是否完整进入上下文，不评价最终回答")
            add(group, r, r["category"], group, score, TEST_ENV + f"python -m scripts.public_{group}", source=PUBLIC[group]["source"])

    auto = data["auto"]
    if (auto["name"] != "auto" or type(auto["version"]) is not int or auto["version"] != 1
            or Counter((r["suite"], r["split"]) for r in auto["cases"]) != {
                ("known", "dev"): 6, ("holdout", "dev"): 12, ("recovery", "test"): 6}):
        raise ValueError("Auto 套题或拆分不符")
    for r in auto["cases"]:
        add("auto", r, r["suite"], "auto", "核对执行、证据、引用、交付与适用的恢复条件",
            TEST_ENV + f'python -m scripts.evaluate_auto_deepseek --suite {r["suite"]}')

    for split, dataset in data["personal"].items():
        if dataset["name"] != Path(PERSONAL[split]).stem:
            raise ValueError("个人跟进题本名称不符")
        strategy = " --strategy A" if split == "test" else ""
        for track in dataset["tracks"]:
            if len(track["steps"]) != (4 if split == "test" else 7) or not track["goal"].strip() or not track["criteria"].strip():
                raise ValueError("跟进委托缺少任务、条件或时点")
            previous = None
            for step in track["steps"]:
                _, previous = _read_step(step, previous)
            item = dict(id=track["id"], title=track["goal"] + " " + track["criteria"], split=split)
            add("personal", item, dataset["name"], "followup", "按委托核对所有时点的处理、引文和重复提醒",
                TEST_ENV + f"python scripts/evaluate_followup.py --dataset backend/evals/{PERSONAL[split]}{strategy}")
    index(rows)
    if any(not isinstance(v, str) or not v.strip() for row in rows for v in row.values()):
        raise ValueError("清单说明或来源不完整")
    if len({(r["source"], r["source_id"]) for r in rows}) != len(rows):
        raise ValueError("同一来源的原题重复")
    expected = {(g, s): n for g, sizes in GROUPS.items() for s, n in zip(("dev", "test"), sizes)}
    if Counter((r["group"], r["split"]) for r in rows) != expected:
        raise ValueError("组别或拆分数量不符")
    return rows, data


def export(rows, path):
    if path.suffix not in (".json", ".csv"):
        raise ValueError("仅支持新建 .json 或 .csv 清单")
    if path.suffix == ".json":
        with path.open("x", encoding="utf-8") as output:
            json.dump(rows, output, ensure_ascii=False, indent=2)
            output.write("\n")
    else:
        with path.open("x", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(rows[0])
            for row in rows:
                writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v
                                 for v in row.values()])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", action="store_true", help="与默认入口相同")
    parser.add_argument("--cohort", choices=("original", "added"), help="原 300 题或新增 100 题")
    parser.add_argument("--group", choices=GROUPS)
    parser.add_argument("--split", choices=("dev", "test"))
    parser.add_argument("--id", action="append", help="按题号筛选，可重复")
    parser.add_argument("--list", action="store_true", help="逐题列出中文目标与执行入口")
    parser.add_argument("--export", type=Path, help="将筛选后的清单另存为新 JSON 或 CSV")
    parser.add_argument("--result", action="append", default=[], metavar="组名=文件",
                        help="按原始完整报告复核，可重复传入。清单筛选不改变评分分母")
    args = parser.parse_args()
    try:
        rows, data = catalog()
        selected = [r for r in rows if (not args.group or r["group"] == args.group)
                    and (not args.cohort or r["cohort"] == args.cohort)
                    and (not args.split or r["split"] == args.split) and (not args.id or r["id"] in args.id)]
        if not selected or args.id and set(args.id) != set(index(selected)):
            raise ValueError("未匹配题号或题号不在筛选范围内")
        lines = ["Agent 400 题 · dev 318 / test 82 · 按用途划分，非盲测",
                 f"筛选后 {len(selected)} 题。委托时点、执行轮次与重复运行不另计题数。"]
        for group in GROUPS:
            sizes = Counter(r["split"] for r in selected if r["group"] == group)
            if sizes:
                lines.append(f"{group:<12} {sizes.total():>3} 题  dev {sizes['dev']:>2}  test {sizes['test']:>2}")
        if args.list or args.id:
            lines.extend(f"{r['group']}  {r['id']}  {r['split']}  {r['cohort']}  {r['category']}  {r['title']}  {r['entry']}"
                         for r in selected)
        lines.append("仅校验题本，不执行任务。未提供报告的组无成绩。workflows 由上游环境执行与评分。")
        if args.result:
            from scripts.public_results import audit
            auto_suites = set()
            auto_protocol = None
            for pair in args.result:
                group, sep, filename = pair.partition("=")
                if not sep or group not in GROUPS or not filename or group == "workflows":
                    raise ValueError("请提供可复核的组名=报告文件，workflows 不接收本地成绩")
                report = read(Path(filename))
                if group == "auto":
                    protocol = tuple(report.get(k) for k in ("scoring_version", "fault_mode", "mode", "thinking", "budget"))
                    if report["suite"] in auto_suites or auto_protocol is not None and protocol != auto_protocol:
                        raise ValueError("Auto 不能重复计分，不同版本、模式或预算请分次复核")
                    auto_protocol = protocol
                    auto_suites.add(report["suite"])
                lines.extend(audit(group, data[group], report))
        if args.export:
            export(selected, args.export)
        print(*lines, sep="\n")
    except (OSError, KeyError, TypeError, AttributeError, ValueError) as exc:
        parser.error(f"任务核对失败，{exc}")


if __name__ == "__main__":
    main()
