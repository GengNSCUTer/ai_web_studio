"""从原问题锚定子目标，并用执行器认可的证据检查可验证部分。"""

from datetime import date

from app.services.evidence_validation import complete_workspace_pages, usable_evidence


def merge_requirements(existing, proposals, original_query):
    result = list(existing)
    for item in proposals:
        if item["anchor"].casefold() not in original_query.casefold():
            continue
        if item["kind"] == "date_coverage":
            try:
                if date.fromisoformat(item["start"]) > date.fromisoformat(item["end"]):
                    continue
            except ValueError:
                continue
        if item not in result and len(result) < 12:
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
        if kind == "resource":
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
