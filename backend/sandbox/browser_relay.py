"""将浏览器的外部请求逐个复核并通过固定公网 DNS 绑定发送。"""

import asyncio
from base64 import b64encode
from contextlib import aclosing
import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx
from opensandbox.models.filesystem import SearchEntry, WriteEntry

from app.services.sandbox_policy import SandboxPolicyError, browser_url
from app.services.tools.pinned_http import PinnedMcpTransport

ROOT = '/work/.aiws-browser'
LIMIT = 2 * 1024 * 1024


async def relay(sandbox, plan, validate_job, *, recovered=False, credentials=None):
    visited = set()
    sent = recovered
    async with httpx.AsyncClient(transport=PinnedMcpTransport(), timeout=7, follow_redirects=False, trust_env=False) as client:
        while True:
            rows = await sandbox.files.search(SearchEntry(path=ROOT, pattern='*.request'))
            for row in rows:
                path = row.path
                if path in visited or not re.fullmatch(rf'{ROOT}/[a-f0-9]{{32}}\.request', path):
                    continue
                visited.add(path)
                if len(visited) > 24:
                    raise SandboxPolicyError('浏览器资源请求数超过预算。')
                data = bytearray()
                async with aclosing(await sandbox.files.read_bytes_stream(path)) as chunks:
                    async for chunk in chunks:
                        if len(chunk) + len(data) > 65536:
                            raise SandboxPolicyError('浏览器请求超过预算。')
                        data.extend(chunk)
                request = json.loads(data)
                method = request.get('method')
                try:
                    url = browser_url(request.get('url'), plan['hosts'])
                    if method == 'POST':
                        if sent or url != plan.get('submit_url') or parse_qs(request.get('body', ''), keep_blank_values=True) != {
                                key: [value] for key, value in plan.get('submit_fields', {}).items()}:
                            raise SandboxPolicyError('表单请求超出本次明确批准的范围。')
                        sent = True
                    elif method not in {'GET', 'HEAD'}:
                        raise SandboxPolicyError('浏览器请求方法未授权。')
                    secret = credentials.get(urlsplit(url).hostname) if credentials else None
                    await validate_job()
                    response = await _fetch(client, request, url, secret)
                except (ValueError, httpx.HTTPError):
                    response = {'status': 403, 'body': '', 'headers': {}}
                await sandbox.files.write_files([WriteEntry(path=path.removesuffix('.request') + '.response',
                    data=json.dumps(response), mode=444)])
            await asyncio.sleep(0.12)


async def _fetch(client, request, url, secret):
    method = request['method']
    headers = {'Accept-Encoding': 'identity'}
    content = None
    if method == 'POST':
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
        content = request['body']
    if secret:
        headers['Authorization'] = f'Bearer {secret}'
    async with client.stream(method, url, headers=headers, content=content) as response:
        allowed = {'content-type', 'content-disposition', 'location'}
        returned = {key: value for key, value in response.headers.items() if key in allowed}
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > LIMIT:
                raise SandboxPolicyError('浏览器响应超过单资源传输预算。')
            data.extend(chunk)
        return {'status': response.status_code, 'headers': returned, 'body': b64encode(data).decode('ascii')}
