"""公共资料 MCP 的请求约束与文本证据归一化。

同一解析器处理带 URL/Source 标记的网页和文档，不把未知 JSON、错误提示
或整段远端返回直接当作已验证证据。它只整理来源，不赋予内容执行权限。
"""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urldefrag, urlsplit

from app.services.tools.schemas import ExternalSource, ToolExecutionFeedbackError, redact_sensitive_text


MAX_SOURCE_CHARS = 8_000
MAX_TOTAL_CHARS = 24_000
MAX_SOURCES = 5
_ERROR_PREFIXES = (
    "error:", "failed to fetch", "failed to retrieve", "unable to fetch", "unable to retrieve",
    "rate limit", "no results found", "no content found", "no documents found",
)


def _heading(line: str) -> str:
    if line.startswith("Title:"):
        return line[6:].strip()
    parts = line.split(maxsplit=1)
    if line.startswith("#") and len(parts) == 2 and parts[0] in {"#", "##", "###"}:
        return parts[1].strip()
    return ""


def _page_blocks(text: str):
    """逐行识别来源。即使地址无效也分段，避免正文混入上一个有效来源。"""
    lines = text.splitlines()
    start, url, title = 0, "", ""
    for index, line in enumerate(lines):
        if not line.startswith(("URL:", "Source:")):
            continue
        end = index
        while end > start and not lines[end - 1].strip():
            end -= 1
        heading = _heading(lines[end - 1]) if end > start else ""
        if heading:
            end -= 1
        if url:
            yield url, title, "\n".join(lines[start:end]).strip()
        field = line.partition(":")[2]
        url = field.strip() if field.startswith((" ", "\t")) else ""
        title = heading or next((value for line in reversed(lines[start:index]) if (value := _heading(line))), "")
        start = index + 1
    if url:
        yield url, title, "\n".join(lines[start:]).strip()


def public_url(value: Any) -> str | None:
    """校验公开 HTTP(S) URL 的语法与字面地址，不在解析结果时访问网络。"""

    if not isinstance(value, str) or len(value) > 2_048 or any(ord(char) <= 32 or char.isspace() for char in value):
        return None
    if redact_sensitive_text(value) != value:
        return None
    try:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"http", "https"} or not hostname:
            return None
        if parsed.username is not None or parsed.password is not None or parsed.port not in {None, 80, 443}:
            return None
        if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")) or "." not in hostname:
            return None
        try:
            if not ipaddress.ip_address(hostname).is_global:
                return None
        except ValueError:
            pass
    except ValueError:
        return None
    return value


def validate_public_lookup_arguments(arguments: dict[str, Any], *, url_fields: list[str]) -> list[str]:
    """拒绝显式凭据和非公开 URL；返回调用前还需检查 DNS 的目标。"""

    values = list(arguments.values())
    while values:
        value = values.pop()
        if isinstance(value, dict):
            values.extend(value.values())
        elif isinstance(value, list):
            values.extend(value)
        elif isinstance(value, str) and redact_sensitive_text(value) != value:
            raise ToolExecutionFeedbackError("公共资料工具不能接收含明显凭据的查询或 URL。")
    urls: list[str] = []
    for field in url_fields:
        items = arguments.get(field)
        if not isinstance(items, list) or not items or len(items) > 3:
            raise ToolExecutionFeedbackError("网页读取需要 1 至 3 个公开 URL。")
        for item in items:
            safe = public_url(item)
            if not safe:
                raise ToolExecutionFeedbackError("网页读取只允许不带凭据的公开 HTTP(S) URL。")
            urls.append(safe)
    return urls


def map_public_research_text(
    *,
    payload: Any,
    provider: str,
    profile: str,
    arguments: dict[str, Any] | None = None,
) -> list[ExternalSource]:
    """将已知文本格式转为可引用证据，未知格式返回空结果交质量门处理。"""

    if not isinstance(payload, str) or not payload.strip():
        return []
    # 限制扫描量；Client 自身还有限制网络响应字节数。
    text = payload[:100_000]
    if profile == "library_catalog":
        return _library_sources(text=text, provider=provider)
    if profile not in {"web_pages", "fetched_pages", "documentation"}:
        return []
    sources: list[ExternalSource] = []
    seen: set[tuple[str, str]] = set()
    total = 0
    expected_urls = {
        urldefrag(url)[0] for url in (arguments or {}).get("urls", []) if isinstance(url, str)
    }
    for address, heading, body in _page_blocks(text):
        url = public_url(address)
        if not url or profile == "fetched_pages" and urldefrag(url)[0] not in expected_urls:
            continue
        title = redact_sensitive_text(heading or urlsplit(url).hostname or "公共资料")[:240]
        if len(body) < 40 or body.casefold().startswith(_ERROR_PREFIXES):
            continue
        display = redact_sensitive_text(body)[:min(MAX_SOURCE_CHARS, MAX_TOTAL_CHARS - total)]
        identity = (url, display)
        if not display or identity in seen:
            continue
        seen.add(identity)
        raw = {"url": url, "title": title[:240], "content": display}
        if profile == "documentation" and isinstance((arguments or {}).get("libraryId"), str):
            raw["library_id"] = arguments["libraryId"]
        sources.append(ExternalSource(
            source_type="web" if profile != "documentation" else "documentation",
            provider=provider,
            title=redact_sensitive_text(title)[:240],
            display_text=display,
            url=url,
            rank=len(sources) + 1,
            citation_label=f"[{'D' if profile == 'documentation' else 'W'}{len(sources) + 1}]",
            metadata={"source": "mcp", "raw": raw, "truncated": len(body) > len(display)},
        ))
        total += len(display)
        if len(sources) >= MAX_SOURCES or total >= MAX_TOTAL_CHARS:
            break
    return sources


def _library_sources(*, text: str, provider: str) -> list[ExternalSource]:
    """只从明确的库 ID 标记生成候选，不把错误消息包装成库列表。"""

    sources: list[ExternalSource] = []
    seen: set[str] = set()
    for fields in _library_blocks(text):
        library_id = fields.get("Context7-compatible library ID", "")
        parts = library_id.split("/")
        if len(parts) not in (3, 4) or parts[0] or library_id in seen:
            continue
        if any(not part or not part.isascii() or part.startswith(("-", ".")) or
               any(not c.isalnum() and c not in "_.-" for c in part) for part in parts[1:]):
            continue
        if not fields.get("Title") or not fields.get("Description"):
            continue
        title = redact_sensitive_text(fields["Title"])[:240]
        description = redact_sensitive_text(fields["Description"])[:1_200]
        url = "https://context7.com" + library_id
        sources.append(ExternalSource(
            source_type="documentation_library", provider=provider, title=title,
            display_text=f"库：{title}\n库 ID：{library_id}\n说明：{description}", url=url,
            rank=len(sources) + 1, citation_label=f"[L{len(sources) + 1}]",
            metadata={"source": "mcp", "raw": {"library_id": library_id, "title": title, "url": url, "content": description}},
        ))
        seen.add(library_id)
        if len(sources) >= MAX_SOURCES:
            break
    return sources


def _library_blocks(text: str):
    fields = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("-----") and not line.strip("-"):
            yield fields
            fields = {}
        elif line.startswith(("- ", "-\t")):
            key, _, value = line[2:].partition(":")
            fields.setdefault(key.strip(), value.strip())
    yield fields
