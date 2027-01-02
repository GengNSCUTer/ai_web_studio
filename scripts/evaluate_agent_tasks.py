"""默认仅校验题本；--execute运行真实业务，--results分析已有结果。"""

from __future__ import annotations

from collections import Counter
import argparse
import json
from pathlib import Path
import sys
import re
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.services.agent_task_evaluation import report, render_html  # noqa: E402


REQUIRED_CASE_KEYS = {"id", "title", "family", "split", "category", "business", "runner", "mode", "query", "expected"}
CATEGORIES = {
    "single_tool": ("chat", "auto", 1),
    "multi_tool": ("chat", "auto", 2),
    "document_task": ("document_task", "auto", 2),
    "knowledge_evidence": ("chat", "quick_chat", 0),
    "file_approval": ("file_approval", "edit_proposal", 1),
}


def valid_selector(item):
    return (isinstance(item, dict) and set(item) == {"document_file", "chunk_index", "contains"}
            and type(item["chunk_index"]) is int and item["chunk_index"] >= 0
            and all(isinstance(item[k], str) and item[k].strip() for k in ("document_file", "contains")))


def validate_dataset(dataset: dict) -> list[str]:
    errors = []
    cases = dataset.get("cases")
    if not isinstance(cases, list) or not cases:
        errors.append("cases必须是非空数组")
        return errors
    if any(not isinstance(case, dict) for case in cases):
        return ['每题必须是对象']
    ids = [case.get("id") for case in cases]
    if any(not isinstance(case_id, str) or not case_id for case_id in ids):
        return ['case id必须是非空字符串']
    if any(not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', case_id) for case_id in ids):
        return ['case id只允许字母、数字、下划线和短横线，禁止产物路径越界']
    if len(ids) != len(set(ids)):
        errors.append("case id重复")
    fixtures = dataset.get("fixtures")
    if not isinstance(fixtures, dict) or not all(isinstance(v, str) and v.strip() for v in fixtures.values()):
        return ["fixtures 必须是非空文本组成的对象"]
    if (dataset.get("name") != "workspace" or type(dataset.get("version")) is not int
            or dataset["version"] != 1 or dataset.get("target_quotas") != dict.fromkeys(CATEGORIES, 20)):
        errors.append("题本名称、版本或配额不符")
    families, used, queries, counts = {}, set(), set(), Counter()
    for index, case in enumerate(cases):
        missing = REQUIRED_CASE_KEYS - set(case)
        if missing:
            errors.append(f"第{index + 1}题缺字段:{','.join(sorted(missing))}")
            continue
        cid, category, exp = case["id"], case["category"], case["expected"]
        if not all(isinstance(case[k], str) and case[k].strip() for k in REQUIRED_CASE_KEYS - {"expected"}):
            errors.append(f"{cid} 题目元数据必须为非空字符串")
            continue
        if category not in CATEGORIES or not isinstance(exp, dict):
            errors.append(f"{cid} 类别或评分字段不合法")
            continue
        runner, mode, size = CATEGORIES[category]
        counts[category, case["split"]] += 1
        if families.setdefault(case["family"], case["split"]) != case["split"]:
            errors.append(f"{cid} 同一任务族跨分组")
        if case["query"] in queries or any(token in case["query"] for token in ("file_id", "workspace.files.", "${file:")):
            errors.append(f"{cid} 重复题目或泄露执行参数")
        queries.add(case["query"])
        if (case["runner"], case["mode"]) != (runner, mode):
            errors.append(f"{cid} 执行链不符")
        files = case.get("files", [])
        if (not isinstance(files, list) or len(files) != size or not all(isinstance(f, str) and f in fixtures for f in files)
                or len(set(files)) != size):
            errors.append(f"{cid} 输入文件不符")
            continue
        used.update(files)
        if size and not exp.get("required_tool_groups"):
            errors.append(f"{cid} 缺少必需的执行校验")
        if mode == "auto" and exp.get("read_files") != files:
            errors.append(f"{cid} 评分目标与输入不一致")
        if runner != "file_approval" and not exp.get("facts"):
            errors.append(f"{cid} 缺少事实评分")
        if runner == "document_task" and case.get("format") not in ("docx", "markdown"):
            errors.append(f"{cid} 缺少文件格式")
        if category == "knowledge_evidence":
            selectors = case.get("expected_chunk_selectors")
            if (not isinstance(selectors, list) or not selectors or not all(map(valid_selector, selectors))
                    or not case.get("index_generation") or not case.get("gold_case") or "knowledge_base_id" in case
                    or not all(exp.get(k) is True for k in ("no_tools", "knowledge_required", "citation_required"))):
                errors.append(f"{cid} 知识证据不完整")
    if used != set(fixtures):
        errors.append("存在未使用的输入文件")
    if counts != {(c, s): n for c in CATEGORIES for s, n in (("dev", 16), ("test", 4))}:
        errors.append("每类须有16道开发题和4道保留题")
    return errors


def validate_results(dataset, rows):
    """结果必须精确对齐题本；缺题和重复题不能改变评测分母。"""
    if dataset.get("name") in ("workspace", "workspace_subset") and (
            not isinstance(rows, dict) or not {"dataset", "dataset_version"} <= rows.keys()):
        return ["工作区报告缺题本名称或版本"]
    if isinstance(rows, dict):
        for field, key in (("dataset", "name"), ("dataset_version", "version")):
            if field in rows and (type(rows[field]) is not type(dataset.get(key)) or rows[field] != dataset.get(key)):
                return [f"结果 {field} 与题本不一致"]
        rows = rows.get("cases")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return ['结果必须是逐题对象数组']
    ids = [row.get('id') for row in rows]
    if any(not isinstance(case_id, str) for case_id in ids):
        return ['结果题号不合法']
    if len(ids) != len(set(ids)):
        return ['结果题号重复']
    targets = {case['id']: case for case in dataset['cases']}
    if set(ids) != set(targets):
        return ['结果存在缺题或未知题号，必须保留未执行项']
    for row in rows:
        target = targets[row['id']]
        if row.get('category') != target['category'] or row.get('runner') != target['runner']:
            return ['结果类别或执行链与题本不一致']
        if row.get('status') not in {'passed', 'partial', 'failed', 'skipped'}:
            return ['结果状态不合法']
        checks = row.get("checks", {})
        if not isinstance(checks, dict):
            return ['结果 checks 必须是对象']
        if row['status'] == 'passed' and (not checks or not all(value is True for value in checks.values())):
            return [f"{row['id']} 声称 passed，但 checks 缺失、为空或存在未通过项"]
    return []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=ROOT / "backend/evals/workspace.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate", action="store_true")
    mode.add_argument("--results", type=Path)
    mode.add_argument('--execute', action='store_true')
    parser.add_argument("--output", type=Path)
    parser.add_argument("--html", type=Path)
    parser.add_argument('--base-url', default='http://127.0.0.1:32007')
    parser.add_argument('--email', default='1528713326@qq.com')
    parser.add_argument('--timeout', type=float, default=240)
    parser.add_argument('--browser-smoke', action='store_true')
    parser.add_argument('--jobs', type=int, default=1, choices=range(1,5))
    parser.add_argument('--case-ids', help='显式子集冒烟；报告名和分母均标记为子集，不冒充完整100题')
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error('--timeout必须大于0')
    if args.output is None:
        name = 'workspace-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        args.output = (ROOT / 'backend/evals/results' / name / 'report.json' if args.execute
                       else ROOT / 'backend/evals/results/workspace_validation.json')
    args.output = args.output.resolve()
    if args.execute and args.output.exists():
        parser.error('执行报告已存在，请用新目录保留每次运行，不能覆盖旧失败')
    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
    errors = validate_dataset(dataset)
    if args.case_ids and not errors:
        chosen=set(args.case_ids.split(','))
        if chosen-{c['id'] for c in dataset['cases']}:
            parser.error('子集含不存在的题号')
        dataset={**dataset,'name':dataset['name']+'_subset','cases':[c for c in dataset['cases'] if c['id'] in chosen],
                 'annotation':dataset['annotation']+' 本次仅显式题号子集冒烟。'}
    if errors:
        payload = {"status": "invalid", "errors": errors, "dataset": dataset.get("name")}
    elif args.execute:
        from agent_task_batch_runner import execute_batch
        payload = execute_batch(dataset, base_url=args.base_url, email=args.email, output=args.output,
                                html_path=(args.html or args.output.with_suffix('.html')).resolve(),
                                timeout=args.timeout, browser_smoke=args.browser_smoke, jobs=args.jobs)
        print(json.dumps({'status': payload['status'], 'summary': payload['summary'],
                          'cleanup': payload['cleanup'], 'report': str(args.output)}, ensure_ascii=False))
        success = (all(row['status'] == 'passed' for row in payload['cases'])
                   and payload['cleanup']['status'] == 'cleaned'
                   and (not args.browser_smoke or payload.get('browser', {}).get('status') == 'passed'))
        raise SystemExit(0 if success else 1)
    elif args.results:
        results = json.loads(args.results.read_text(encoding="utf-8"))
        result_rows = results.get('cases') if isinstance(results, dict) else results
        result_errors = validate_results(dataset, results)
        if result_errors:
            payload = {'status': 'invalid', 'errors': result_errors}
        else:
            payload = report(dataset, result_rows)
            payload["status"] = "analyzed_results"
    else:
        payload = {
            "status": "validated_only",
            "dataset": dataset["name"],
            "available_cases": len(dataset["cases"]),
            "target_total": sum(dataset["target_quotas"].values()),
            "category_counts": {category: sum(case["category"] == category for case in dataset["cases"]) for category in sorted(CATEGORIES)},
            "note": "题本结构有效，但没有执行任务；不能把validated_only当作成功率。",
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    if args.html and payload.get("status") == "analyzed_results":
        args.html.parent.mkdir(parents=True, exist_ok=True)
        args.html.write_text(render_html(payload), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    raise SystemExit(0 if payload["status"] != "invalid" else 2)


if __name__ == "__main__":
    main()
