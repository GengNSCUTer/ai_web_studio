"""受限的本地守卫复核提示。只关联同一对象的可见结果，不签发执行凭证。"""

from dataclasses import replace

from app.services.tools.schemas import HostAccess
from app.services.tools.workflow import ToolWorkflowService


def expected_lookup(call, fingerprint, resolve):
    target = resolve(call.tool_key)
    rule = target.precondition if target else {}
    if rule.get("kind") != "local_guard" or not rule.get("verify_with") or call.result_bindings:
        return None
    lookup = resolve(rule["verify_with"])
    if (not lookup or target.host_access is not HostAccess.LOCAL_READ or lookup.host_access is not HostAccess.LOCAL_READ
            or not target.plugin_identity or target.plugin_identity != lookup.plugin_identity
            or ToolWorkflowService.call_fingerprint_for(call) != fingerprint):
        return None
    keys = lookup.input_schema.get("required", ())
    if not keys or not set(keys) <= set(rule["fields"]).intersection(call.arguments):
        return None
    probe = replace(call, tool_key=lookup.tool_key, arguments={name: call.arguments[name] for name in keys})
    return ToolWorkflowService.call_fingerprint_for(probe)


def matches_lookup(call, fingerprint, source):
    # 只认完整原值，不能按绑定模板、截断文字或其他对象的查询拼接。
    raw = source.metadata
    return (not call.result_bindings and not raw.get("evidence_pretruncated")
            and ToolWorkflowService.call_fingerprint_for(call) == fingerprint
            and all(type(raw.get(k)) is type(v) and raw[k] == v for k, v in call.arguments.items()))


def review(agent, rules, candidates, execution, sources):
    tools = {tool["tool_key"]: tool for tool in candidates if tool.get("read_only")}
    steps = agent.get("step_status", ())
    for key, rule in rules.items():
        lookup = rule.get("verify_with")
        if rule["kind"] != "local_guard" or key not in tools or lookup not in tools:
            continue
        fields = rule["fields"]
        if not set(fields) <= tools[key]["input_schema"].get("properties", {}).keys():
            continue
        latest = next((row for row in reversed(steps) if row["tool_key"] == key), None)
        if not latest or not (expected := latest.get("expected_lookup")):
            continue
        after = max(latest["batch"], agent.get("last_change_batch", 0))
        if any(row["tool_key"] == key and row["status"] == "returned" and row.get("batch", 0) >= latest["batch"]
               for row in steps):
            continue
        matches = [int(ref) for ref, row in agent.get("step_refs", {}).items()
                   if row["tool_key"] == lookup and row["batch"] > after and row.get("lookup") == expected]
        if len(matches) != 1 or not 0 < matches[0] <= len(sources):
            continue
        ref = matches[0]
        raw = sources[ref - 1].metadata
        for item in execution.get("observations", ()):
            facts = item.get("metadata", {})
            if (item.get("ref") == ref and item.get("observation_kind") == "tool_evidence_projection"
                    and item.get("excerpt_status") in ("available", "facts_only")
                    and facts.get("tool_key") == raw.get("tool_key") == lookup
                    and all(type(raw.get(k)) in (str, bool, int, float) and facts.get(k)
                            and facts[k] == str(raw[k]) for k in fields)):
                return dict(target=key, ref=ref, fields=fields)
