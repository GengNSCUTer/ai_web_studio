"""从原问题锚定子目标，并用执行器认可的证据检查可验证部分。"""

from datetime import date

from app.services.evidence_validation import complete_workspace_pages, usable_evidence
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.task_spec import TaskSpec, missing_file_targets


def merge_requirements(existing, proposals, original_query):
    result = list(existing)
    if not proposals:
        return result
    intent = parse_file_intent(original_query)
    references = {target.split(":", 1)[1]: target for target in (*intent.required, *intent.candidates)}
    # 每轮输出已有 Token 上限，跨轮只保留有效且不同的要求，避免后续声明静默丢失。
    seen = {tuple(sorted(item.items())) for item in result}
    query = original_query.casefold()
    for item in proposals:
        if item["anchor"].casefold() not in query:
            continue
        if item["kind"] == "resource":
            # ID 和文件名区分大小写；目标和锚点不能各自借用不相关的原文片段。
            target = item["target"]
            if (not target or target not in item["anchor"] or item["anchor"] not in original_query
                    or intent.forbid_files or (intent.references and target not in references)):
                continue
            if target in references:
                # 由服务端标注来源类型；模型不能让同名的历史产物冒充本轮文件。
                item = {**item, "workspace_target": references[target]}
        if item["kind"] == "date_coverage":
            try:
                if date.fromisoformat(item["start"]) > date.fromisoformat(item["end"]):
                    continue
            except ValueError:
                continue
        key = tuple(sorted(item.items()))
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def check_requirements(requirements, sources, *, complete=False):
    complete_pages = complete_workspace_pages(sources)
    available = [source for source in sources if not source.metadata.get("agent_evidence_stale")
                 and (usable_evidence(source, complete=complete) or id(source) in complete_pages)]
    # 此字段只由注册的受审运行器写入。外部正文、raw 和模型计划都不能自报完成。
    facts = [source.metadata["verified_result"] for source in available
             if source.metadata.get("tool_key") == "workspace.files.inspect_csv" and isinstance(source.metadata.get("verified_result"), dict)]
    report = []
    for requirement in requirements:
        kind, target = requirement["kind"], requirement["target"]
        relevant = [item for item in facts if not target or target in (item.get("resource"), item.get("resource_name"))]
        groups = {group["name"]: group for item in relevant for group in item.get("groups", [])
                  if isinstance(group, dict) and isinstance(group.get("name"), str) and group["name"]}
        if kind == "resource" and requirement.get("workspace_target"):
            spec = TaskSpec(requirement["anchor"], ("workspace.files.read",), "required_tools",
                            required_files=(requirement["workspace_target"],))
            matched = not missing_file_targets(spec, available)
        elif kind == "resource":
            matched = any(source.source_type in {"workspace_file_read", "agent_artifact_read"}
                          and (id(source) in complete_pages or (usable_evidence(source, complete=True)
                               and not source.metadata.get("evidence_pretruncated"))) and target and target in (
                              source.metadata.get("file_name"), source.metadata.get("file_id"),
                              source.metadata.get("artifact_id")) for source in available)
        elif kind == "approval":
            matched = any(source.source_type == "workspace_file_revision" and source.metadata.get("tool_key") == "workspace.files.apply_edit"
                          and source.metadata.get("applied") is True
                          and (not target or target == source.metadata.get("file_id")) for source in available)
        elif kind == "artifact":
            matched = any((source.source_type == "agent_artifact_read" and source.metadata.get("artifact_id")
                           and (not target or target == source.metadata["artifact_id"]))
                          or (source.source_type == "agent_artifact_file"
                              and source.metadata.get("tool_key") == "agent.artifacts.render"
                              and source.metadata.get("artifact_id")
                              and (not target or target in (source.metadata["artifact_id"], source.metadata.get("file_name"))))
                          or (source.source_type == "sandbox_result" and source.metadata.get("tool_key") == "sandbox.jobs.get"
                              and source.metadata.get("status") == "succeeded"
                              and source.metadata.get("artifact_names")
                              and (not target or target in source.metadata["artifact_names"])) for source in available)
        elif kind == "date_coverage":
            matched = any(item.get("coverage_complete") is True
                          and item.get("coverage_start", "9999") <= requirement["start"]
                          and item.get("coverage_end", "") >= requirement["end"] for item in relevant)
        elif kind == "page_coverage":
            matched = any(item.get("coverage_complete") is True for item in relevant) or any(
                id(source) in complete_pages and (not target or target in (source.metadata.get("file_id"),
                    source.metadata.get("file_name"))) for source in available)
        elif kind == "group_count":
            matched = len(groups) >= requirement["minimum"]
        else:
            matched = sum(type(item.get("count")) is int and item["count"] > 0 and bool(item.get("evidence"))
                          for item in groups.values()) >= requirement["minimum"]
        report.append({"kind": kind, "anchor": requirement["anchor"], "status": "verified" if matched else "unverified"})
    return report


def apply_requirement_report(payload, report, *, has_spec, terminal_reason, has_sources):
    """工具组装与最终治理按各自实际保留的证据复核，异常终止不能因曾读到正文而成功。"""
    payload["agent_requirements"] = report
    if not report:
        return
    verified = all(row["status"] == "verified" for row in report)
    incomplete = "partial" if has_sources else "blocked"
    if has_spec:
        if not verified and payload["status"] == "complete":
            payload["status"] = incomplete
        return
    if verified and terminal_reason == "completed":
        payload.update(status="complete", reason="completed")
    else:
        payload.update(status=incomplete, reason=terminal_reason if terminal_reason and terminal_reason != "completed"
                       else "task_evidence_incomplete")
