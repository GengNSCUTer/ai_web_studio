"""仅接收可完整读取的短公开文本，拒绝页面摘录、重定向及不明确的响应。"""

import asyncio
import json
import httpx

from app.services.research_scope import safe_link
from app.services.tools.pinned_http import PinnedMcpTransport
from app.services.tools.public_research import MAX_SOURCE_CHARS
from app.services.tools.action_guard import contains_secret, contains_personal
from app.services.tools.schemas import ExternalSource, ToolExecutionFeedbackError


async def read_document(url):
    if not safe_link(url):
        raise ToolExecutionFeedbackError('只接受指定的公开 HTTPS 文本链接。')
    try:
        async with asyncio.timeout(12), httpx.AsyncClient(transport=PinnedMcpTransport(allow_private=False),
                trust_env=False, follow_redirects=False, timeout=8, headers={'Accept-Encoding': 'identity'}) as client:
            async with client.stream('GET', url) as response:
                headers = response.headers
                mime = headers.get('content-type', '').split(';')[0].strip().lower()
                length = int(headers.get('content-length', '0'))
                if (response.status_code != 200 or headers.get('content-encoding', 'identity') != 'identity'
                        or 'content-range' in headers or 'transfer-encoding' in headers
                        or mime not in {'text/plain', 'text/markdown', 'application/json'}
                        or (response.charset_encoding or 'utf-8').lower() not in {'utf-8', 'utf8'}
                        or not 0 < length <= MAX_SOURCE_CHARS * 4):
                    raise ValueError()
                buffer = bytearray()
                async for block in response.aiter_raw():
                    if len(buffer) + len(block) > length:
                        raise ValueError()
                    buffer.extend(block)
                content = buffer.decode('utf-8')
                if (len(buffer) != length or not content.strip() or len(content) > MAX_SOURCE_CHARS
                        or contains_secret(content) or contains_personal(content) or '\x00' in content):
                    raise ValueError()
                if mime == 'application/json':
                    json.loads(content)
    except (httpx.HTTPError, ValueError, OSError, TimeoutError, RecursionError):
        raise ToolExecutionFeedbackError('无法核验完整的公开 UTF-8 短文档。') from None
    return [ExternalSource('web', 'public_document', url, content, url=url, metadata={
        'coverage_complete': True, 'page_body_chars': len(content.strip()), 'raw': {'content': content, 'url': url}})], {
        'adapter_type': 'public_document', 'operation': 'read', 'bytes': length}
