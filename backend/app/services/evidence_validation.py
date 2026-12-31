"""统一核对证据正文与质量，调用方据任务语义决定是否接受节选。"""


def usable_evidence(source, *, complete=False):
    metadata = getattr(source, "metadata", None) or {}
    return (getattr(source, "used_in_prompt", True) and bool(str(getattr(source, "display_text", "") or "").strip())
            and not metadata.get("empty_reason") and metadata.get("quality_status", "valid") == "valid"
            and getattr(source, "source_type", "") not in {"tool_error_feedback", "tool_quality_feedback"}
            and (not complete or not metadata.get("citation_body_truncated")))


def workspace_page_range(source):
    """只接受仍可用、页正文未被再次裁剪的工作区读取，末页以空游标结束。"""
    metadata = source.metadata
    if (source.source_type != "workspace_file_read" or source.provider != "workspace"
            or metadata.get("tool_key") != "workspace.files.read" or metadata.get("agent_evidence_stale")
            or not usable_evidence(source) or not metadata.get("revision_id") or not metadata.get("file_id")
            or metadata.get("page_body_chars") != len(source.display_text.strip())):
        return None
    start = metadata.get("line_start"), metadata.get("start_char")
    end = metadata.get("next_line"), metadata.get("next_char")
    if not all(type(value) is int for value in start):
        return None
    if end != (None, None) and (not all(type(value) is int for value in end) or end <= start):
        return None
    identity = metadata["file_id"], metadata["revision_id"]
    return identity, start, end


def complete_workspace_pages(sources):
    """同一文件和版本，从第一行连续读至文件末尾时才算完整正文。"""
    groups = {}
    for source in sources:
        page = workspace_page_range(source)
        if page is None:
            continue
        identity, start, end = page
        groups.setdefault(identity, {}).setdefault(start, []).append((end, id(source)))
    verified = set()
    for pages in groups.values():
        routes = {(None, None): set()}
        for start in sorted(pages, reverse=True):
            for end, source_id in pages[start]:
                if end in routes:
                    routes.setdefault(start, set()).update(routes[end], (source_id,))
        verified.update(routes.get((1, 0), ()))
    return verified
