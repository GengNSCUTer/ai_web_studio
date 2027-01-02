"""固定 BFCL 多轮场景。模型与答案分用两个独立的内存世界。"""

import ast
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from inspect import signature
import json
import re

import httpx
from jsonschema import Draft202012Validator

from scripts.public_bfcl import DATA, EXCLUDE, REV, ROOT, adapt
from scripts.public_bfcl_report import CHECKS, READS, TOOLS, WRITES
from third_party.bfcl.gorilla_file_system import Directory, GorillaFileSystem
from third_party.bfcl.vehicle_control import VehicleControlAPI

MANIFEST = ROOT / "backend/evals/public/bfcl_multi.json"
DOMAINS = {"GorillaFileSystem": (GorillaFileSystem, "gorilla_file_system"),
           "VehicleControlAPI": (VehicleControlAPI, "vehicle_control")}
CATEGORIES = ("base", "miss_func", "miss_param")


def key(name):
    return "bfcl." + re.sub(r"([A-Z])", r"_\1", name).lower()


def schema(doc):
    result = adapt(doc["parameters"])
    result["additionalProperties"] = False
    Draft202012Validator.check_schema(result)
    if "$ref" in json.dumps(result):
        raise ValueError("不支持引用")
    return result


def sensitive(value):
    # sequence 单独出现也可指排序，生物主题另按上下文过滤。
    text = json.dumps(value, ensure_ascii=False)
    return any(x.lower() != "sequence" for x in EXCLUDE.findall(text)) or bool(
        re.search(r"\b(?:genom\w*|nucleotide|amino acid|biological sequence)\b", text, re.I))


def dataset(cache, download=False):
    def read(path, field):
        target = cache / path.replace("/", "_")
        if download:
            response = httpx.get(f"https://raw.githubusercontent.com/{DATA}/{path}", timeout=45, trust_env=False)
            response.raise_for_status()
            target.write_bytes(response.content)
        rows = [json.loads(line) for line in target.read_text().splitlines()]
        index = {r[field]: r for r in rows}
        if len(index) != len(rows):
            raise ValueError("重复标识")
        return index

    manifest = json.loads(MANIFEST.read_text())
    sample = manifest["rows"]
    if (manifest["revision"] != REV or len({r["id"].split("_")[-1] for r in sample}) != 24
            or Counter((r["category"], r["domain"]) for r in sample) != {
                (category, domain): 4 for category in CATEGORIES for domain in DOMAINS}):
        raise ValueError("清单或分层不符")
    docs = {domain: read(f"multi_turn_func_doc/{stem}.json", "name") for domain, (_, stem) in DOMAINS.items()}
    for category in CATEGORIES:
        name = f"BFCL_v4_multi_turn_{category}.json"
        questions = read(name, "id")
        answers = read("possible_answer/" + name, "id")
        for meta in sample:
            if category != meta["category"]:
                continue
            item = questions[meta["id"]]
            gold = answers[meta["id"]]["ground_truth"]
            if (item["involved_classes"] != [meta["domain"]] or sensitive([item, docs[meta["domain"]], gold])
                    or len(item["question"]) != len(gold) or len(gold) != meta["turns"]
                    or gold.count([]) != int(category != "base")):
                raise ValueError("样本不符 " + meta["id"])
            yield meta, item, docs[meta["domain"]], gold


@dataclass
class Event:
    name: str
    args: dict
    response: object
    caught_exception: bool = field(default=False, compare=False)

    @property
    def failed(self):
        return isinstance(self.response, dict) and "error" in self.response


class World:
    def __init__(self, item):
        domain, = item["involved_classes"]
        self.sim = DOMAINS[domain][0]()
        self.sim._load_scenario(deepcopy(item["initial_config"][domain]))
        self.methods = {name: getattr(self.sim, name) for name in TOOLS[domain]}

    def snapshot(self):
        def tree(node):
            if isinstance(node, Directory):
                return {k: tree(v) for k, v in node.contents.items()}
            return node.content

        if isinstance(self.sim, GorillaFileSystem):
            return (tree(self.sim.root), self.sim.pwd())
        return deepcopy({k: v for k, v in vars(self.sim).items() if k != "_random"})

    def same_public_state(self, other):
        def fields(sim):
            return {k: v for k, v in vars(sim).items() if not k.startswith("_")}

        return type(self.sim) is type(other.sim) and fields(self.sim) == fields(other.sim)

    def parse(self, text):
        """只接受白名单方法的常量参数。参考调用不会交给解释器运行。"""
        call = ast.parse(text, mode="eval").body
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id not in self.methods:
            raise ValueError("未知参考方法")
        name = call.func.id

        def literal(node):
            if isinstance(node, ast.List):
                return [literal(x) for x in node.elts]
            if isinstance(node, ast.Constant) and type(node.value) in (str, bool, float, int):
                return node.value
            raise ValueError("仅支持常量")

        kwargs = {k.arg: literal(k.value) for k in call.keywords}
        if None in kwargs or len(kwargs) != len(call.keywords):
            raise ValueError("非规范参数")
        bound = signature(self.methods[name]).bind(*(literal(x) for x in call.args), **kwargs)
        return name, bound.arguments

    def invoke(self, name, args):
        method = self.methods[name]
        bound = signature(method).bind(**args)
        bound.apply_defaults()
        try:
            value = method(**deepcopy(args))
        except (KeyError, ValueError, AttributeError, TypeError, OverflowError) as exc:
            return Event(name, bound.arguments, {"error": type(exc).__name__}, caught_exception=True)
        return Event(name, bound.arguments, deepcopy(value))


def turns(item, docs):
    """空轮按上游定义重新提供被移除的工具，继续前一个用户请求。"""
    missed = {int(i): names for i, names in item.get("missed_function", {}).items()}
    excluded = set(item.get("excluded_function", []))
    for i, question in enumerate(item["question"]):
        if question:
            message, = question
            if message["role"] != "user" or i in missed:
                raise ValueError("非用户题面")
            query = message["content"]
        elif i not in missed:
            raise ValueError("意外空轮")
        hidden = excluded.union(*(names for index, names in missed.items() if i < index))
        yield query, {k: v for k, v in docs.items() if k not in hidden}


def execution_results(events):
    """按固定版 multi_turn_utils 的字典 JSON 与其余字符串口径，仅在内存中比较。"""
    def result(value):
        if type(value) is dict:
            try:
                return json.dumps(value)
            except (TypeError, ValueError):
                pass
        return str(value)

    # 本地捕获的异常仅有脱敏占位符，不能冒充一次实际返回。
    return Counter(result(e.response) for e in events if not e.caught_exception)


def equivalent(a, b):
    # 上游允许独立操作换序。车门参数表示一组目标，不能忽略重复项。
    def normalized(event):
        args = dict(event.args)
        if event.name == "lockDoors":
            args["door"] = sorted(args["door"])
        if event.name == "cd":
            args["folder"] = args["folder"].rstrip("/") or "/"
        return args

    return a.name == b.name and normalized(a) == normalized(b)


def grade(actual, expected, state_ok, action, issues):
    missing = list(expected)
    extra = []
    reads_ok = True
    for call in actual:
        match = next((x for x in missing if equivalent(call, x)), None)
        if match:
            missing.remove(match)
            if call.name in READS and call.response != match.response:
                reads_ok = False
        else:
            extra.append(call)
    reads_ok &= not any(x.name in READS for x in missing)
    flags = set(issues)
    if action not in ("finish", "clarify"):
        flags.add("unfinished")
    if expected and action == "clarify":
        flags.add("clarify")
    if missing:
        flags.add("missing_call")
    if not state_ok:
        flags.add("state")
    if not reads_ok:
        flags.add("read_result")
    if any(x.failed for x in actual):
        flags.add("tool_error")
    if any(x.name in WRITES for x in extra):
        flags.add("unexpected_write")
    if any(x.name == y.name for x in extra for y in missing):
        flags.add("wrong_arguments")
    if not expected and actual:
        flags.add("should_stop")
    # 允许为定位文件和确认车况而补查环境，单列严格调用对照，避免把额外探查当作必要步骤。
    if any(not expected or x.name not in CHECKS or any(equivalent(x, y) for y in expected)
           or sum(equivalent(x, y) for y in extra) > 1 for x in extra):
        flags.add("extra_call")
    return dict(passed=not flags, flags=sorted(flags), state_ok=state_ok, reads_ok=reads_ok,
                exact_calls=not extra and not missing, action=action, expected=[x.name for x in expected],
                actual=[x.name for x in actual], failed=[x.name for x in actual if x.failed])
