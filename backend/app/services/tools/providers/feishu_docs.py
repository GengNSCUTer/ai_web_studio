"""使用当前用户保存的飞书 user_access_token 读取已授权 Docx。"""
import json
from urllib.parse import urlsplit

import httpx

from app.services.tools.schemas import ExternalSource, ToolExecutionFeedbackError


def _document_id(value):
    return isinstance(value, str) and 8 <= len(value) <= 128 and value.isascii() and value.isalnum()


def docx_reference(value):
    if _document_id(value):
        return value, None
    url = urlsplit(value)
    document = url.path[6:].removesuffix("/") if url.path.startswith("/docx/") else ""
    if (url.scheme != "https" or not url.hostname or not url.hostname.endswith((".feishu.cn", ".larksuite.com"))
            or url.username or url.password or url.port not in (None, 443) or not _document_id(document)):
        raise ToolExecutionFeedbackError("请提供飞书 Docx 链接或文档标识。")
    return document, f"https://{url.hostname}/docx/{document}"


async def read_feishu_docx(call, token):
    document, url = docx_reference(call.arguments["document"])
    params = {"page_size": call.arguments.get("page_size", 20)}
    if cursor := call.arguments.get("page_token"):
        params["page_token"] = cursor
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=False, trust_env=False) as http:
            async with http.stream("GET", f"https://open.feishu.cn/open-apis/docx/v1/documents/{document}/blocks",
                                   params=params, headers={"Authorization": f"Bearer {token}"}) as response:
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > 2 * 1024 * 1024:
                        raise ToolExecutionFeedbackError("飞书单页内容过大，请降低 page_size 后重试。")
                    raw.extend(chunk)
        body = json.loads(raw)
        if body.get("code") != 0:
            raise ToolExecutionFeedbackError("飞书拒绝读取文档，请检查用户权限、应用范围和访问令牌。")
        page = body["data"]
        rows = []
        for block in page.get("items", []):
            for value in block.values():
                if isinstance(value, dict) and isinstance(value.get("elements"), list):
                    text = "".join((segment.get("text_run") or {}).get("content", "") for segment in value["elements"])
                    if text.strip():
                        rows.append(text)
        cursor = page.get("page_token") if page.get("has_more") else None
        text = "\n".join(rows) or "该页无文本块。"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise ToolExecutionFeedbackError("飞书请求失败，请检查用户权限、网络或访问令牌。") from None
    return [ExternalSource("feishu_document", "feishu", "飞书文档正文", text, url=url,
                           metadata={"document": document, "next_page_token": cursor})], {"has_more": bool(cursor)}
