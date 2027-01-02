"""公开工作流清单及材料分发。只读数据，不调用工具、模型或第三方评测器。"""

import argparse
import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "backend/evals/public/workflows.json"
CACHE = ROOT / ".runtime/public-workflows"
# 下载仅使用固定源和版本。不能由任务文本、链接或本地数据指定下载地址。
ORIGINS = {
    "toolathlon": ("https://github.com/hkust-nlp/Toolathlon", "702e7ff5a0c49c341097642e42218431fca19018"),
    "atlas": ("https://huggingface.co/datasets/ScaleAI/MCP-Atlas", "8c563b55d7c967755f474299848049834d624617"),
    "tau2": ("https://github.com/sierra-research/tau2-bench", "9826b62bc1ef4d00e70339c0d84a083d7e35ec79"),
}
SIZES = {"toolathlon": 30, "atlas": 30, "tau2": 70}
PATTERNS = {"toolathlon": r"[a-z0-9]+(?:-[a-z0-9]+)*", "atlas": r"[a-f0-9]{24}", "tau2": r"(retail|airline)/(0|[1-9][0-9]*)"}


def _has_text(record, fields):
    return isinstance(record, dict) and all(isinstance(record.get(k), str) and record[k].strip() for k in fields)


def validate(manifest):
    """只用标准库核对样本身份、分组与定位信息，允许离线列题。"""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("rows"), list):
        raise ValueError("缺少工作流题目列表")
    sources = manifest.get("sources")
    if not isinstance(sources, dict) or sources.keys() != ORIGINS.keys():
        raise ValueError("工作流来源不符")
    for name, origin in ORIGINS.items():
        spec = sources[name]
        if (not _has_text(spec, ("url", "revision", "license", "dependencies", "runner", "score"))
                or (spec["url"], spec["revision"]) != origin
                or spec["license"] != ("CC-BY-4.0" if name == "atlas" else "MIT")):
            raise ValueError(f"来源版本或运行说明不符：{name}")
    seen, titles, requests = set(), set(), set()
    groups, tests, domains = Counter(), Counter(), Counter()
    for row in manifest["rows"]:
        if not _has_text(row, ("id", "title", "request", "check", "source", "source_id", "split")):
            raise ValueError("题目字段不完整")
        source, original = row["source"], row["source_id"]
        if (source not in ORIGINS or not re.fullmatch(PATTERNS[source], original)
                or row["id"] != source + "-" + original.replace("/", "-") or row["split"] not in ("dev", "test")):
            raise ValueError(f"无效题号或分组：{row['id']}")
        if row["id"] in seen or row["title"] in titles or row["request"] in requests:
            raise ValueError(f"重复题目：{row['id']}")
        seen.add(row["id"])
        titles.add(row["title"])
        requests.add(row["request"])
        groups[source] += 1
        tests[source] += row["split"] == "test"
        if source == "tau2":
            domains[original.split("/")[0]] += 1
        if source == "toolathlon" and (not isinstance(row.get("servers"), list) or not row["servers"]
                or not isinstance(row.get("setup"), list)
                or not all(isinstance(v, str) and v.strip() for v in row["servers"] + row["setup"])):
            raise ValueError("缺少模拟服务或初始化路径")
    added = Counter((r["source_id"].split("/")[0], r["split"], r["cohort"])
                    for r in manifest["rows"] if "cohort" in r)
    if added != {("retail", "dev", "added"): 14, ("retail", "test", "added"): 4,
                 ("airline", "dev", "added"): 10, ("airline", "test", "added"): 2}:
        raise ValueError("新增模拟任务领域或分组不符")
    if groups != SIZES or domains != {"retail": 42, "airline": 28} or tests != {k: v // 5 for k, v in SIZES.items()}:
        raise ValueError("工作流各源、领域或分组数量不符")
    return dict(total=len(seen), dev=len(seen) - sum(tests.values()), test=sum(tests.values()), by_source=dict(groups))


def _location(row):
    name, original = row["source"], row["source_id"]
    url, revision = ORIGINS[name]
    if name == "atlas":
        return f"{url}/resolve/{revision}/MCP-Atlas.parquet", f"{name}/{revision}/MCP-Atlas.parquet"
    if name == "toolathlon":
        path = f"tasks/finalpool/{original}/docs/task.md"
    else:
        path = f"data/tau2/domains/{original.split('/')[0]}/tasks.json"
    return f"{url.replace('github.com', 'raw.githubusercontent.com')}/{revision}/{path}", f"{name}/{revision}/{path}"


def _download(item):
    url, path = item
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with urlopen(url, timeout=60) as response:
        data = response.read(32 * 1024 * 1024 + 1)
    if not data or len(data) > 32 * 1024 * 1024:
        raise ValueError(f"公开数据大小异常：{path.name}")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def _index(path, field):
    if field == "TASK":
        try:
            import pyarrow.parquet as parquet
        except ImportError:
            raise SystemExit("读取 MCP-Atlas.parquet 需要安装 pyarrow") from None
        records = parquet.ParquetFile(path).read(columns=["TASK", "PROMPT", "ENABLED_TOOLS", "GTFA_CLAIMS"]).to_pylist()
    else:
        records = json.loads(path.read_text(encoding="utf-8"))
    indexed = {r[field]: r for r in records}
    if len(indexed) != len(records):
        raise ValueError(f"上游题号重复：{path.name}")
    return indexed


def _material(row, record, source):
    """白名单构造三种独立视图。不能把完整记录、轨迹、验收说明传给被测助手。"""
    name, original = row["source"], row["source_id"]
    evaluation = dict(source_id=original, entry=source["score"].format(source_id=original))
    if name == "toolathlon":
        return {"agent": {"prompt": record}, "evaluator": evaluation}
    if name == "atlas":
        tools = json.loads(record["ENABLED_TOOLS"])
        # 上游断言列使用 Python 字面量表示，禁止执行轨迹或模型代码。
        claims = ast.literal_eval(record["GTFA_CLAIMS"])
        if (not isinstance(tools, list) or not tools or not isinstance(claims, list) or not claims
                or not all(isinstance(c, str) and c.strip() for c in claims)):
            raise ValueError(f"工具或检查项为空：{original}")
        evaluation["claims"] = claims
        return {"agent": {"prompt": record["PROMPT"], "enabled_tools": tools}, "evaluator": evaluation}
    # τ² 没有预制首句。用户模型读私有目标，客服仅收到模拟器生成的对话。
    if not record["user_scenario"].get("instructions") or not record["evaluation_criteria"].get("reward_basis"):
        raise ValueError(f"缺少模拟任务或评分依据：{original}")
    evaluation["evaluation_criteria"] = record["evaluation_criteria"]
    return {"agent": {"domain": original.split("/")[0], "messages": []},
            "simulator": {"user_scenario": record["user_scenario"]}, "evaluator": evaluation}


def load_materials(manifest, cache=CACHE, *, download=False, task_id=None):
    validate(manifest)
    rows = [r for r in manifest["rows"] if task_id is None or r["id"] == task_id]
    if not rows:
        raise ValueError("题号不在清单内")
    if download:
        files = {(url, cache / path) for url, path in map(_location, rows)}
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(_download, sorted(files)))
    indexes, materials, prompts = {}, {}, set()
    for row in rows:
        path = cache / _location(row)[1]
        if not path.is_file():
            raise ValueError(f"缺少公开缓存，请先运行 --download：{path.name}")
        if row["source"] == "toolathlon":
            record = path.read_text(encoding="utf-8")
        else:
            if path not in indexes:
                indexes[path] = _index(path, "TASK" if row["source"] == "atlas" else "id")
            key = row["source_id"].split("/")[-1]
            if key not in indexes[path]:
                raise ValueError(f"固定上游未找到该题：{row['id']}")
            record = indexes[path][key]
        parts = _material(row, record, manifest["sources"][row["source"]])
        text = (parts["simulator"]["user_scenario"]["instructions"]["reason_for_call"]
                if "simulator" in parts else parts["agent"]["prompt"])
        normalized = " ".join(text.casefold().split())
        if not normalized or normalized in prompts:
            raise ValueError(f"原题为空或重复：{row['id']}")
        prompts.add(normalized)
        materials[row["id"]] = parts
    return materials


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="仅下载固定版本公开材料到本地缓存并校验")
    parser.add_argument("--check", action="store_true", help="从本地缓存实际读取全部选中题目")
    parser.add_argument("--id", help="按题号输出一个角色的 JSON")
    parser.add_argument("--role", choices=["agent", "simulator", "evaluator"], default="agent")
    args = parser.parse_args()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    try:
        result = validate(manifest)
        if args.role != "agent" and not args.id:
            parser.error("导出私有材料必须指定单题 --id")
        if args.download or args.check or args.id:
            loaded = load_materials(manifest, download=args.download, task_id=args.id)
            result["loaded"] = len(loaded)
            if args.id:
                if args.role not in loaded[args.id]:
                    parser.error("只有 τ² 任务包含模拟用户")
                result = loaded[args.id][args.role]
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
