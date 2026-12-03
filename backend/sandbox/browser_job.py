"""Playwright 通过 Worker 中继访问受控站点。"""

from base64 import b64decode
import json
from pathlib import Path
from time import sleep
from uuid import uuid4

from playwright.sync_api import sync_playwright

ROOT = Path('/work/.aiws-browser')


def request(route):
    # 每个请求使用独立的响应身份，以便恢复时识别同一命令的请求。
    req = route.request
    nonce = uuid4().hex
    request_file = ROOT / f'{nonce}.request'
    value = json.dumps({'url': req.url, 'method': req.method, 'body': req.post_data or ''})
    if len(value) > 65536:
        route.abort()
        return
    temp = request_file.with_suffix('.tmp')
    temp.write_text(value)
    temp.replace(request_file)
    response = ROOT / f'{nonce}.response'
    for _ in range(160):
        if response.is_file():
            payload = json.loads(response.read_text())
            route.fulfill(status=payload['status'], headers=payload['headers'], body=b64decode(payload['body']))
            return
        sleep(0.1)
    route.abort()


def main():
    plan = json.loads(Path('/work/.aiws-browser-plan.json').read_text())
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=['--no-sandbox', '--disable-dev-shm-usage'])
        context = browser.new_context(java_script_enabled=False, accept_downloads=True, service_workers='block')
        context.route('**/*', request)
        page = context.new_page()
        page.set_default_timeout(20000)
        if plan.get('download'):
            with page.expect_download() as item:
                try:
                    page.goto(plan['url'], wait_until='domcontentloaded')
                except Exception:
                    pass
            item.value.save_as('/work/out/' + plan['download'])
            return
        response = page.goto(plan['url'], wait_until='domcontentloaded')
        if not response or not response.ok:
            raise RuntimeError('网页没有返回成功响应')
        for action in plan.get('actions', []):
            element = page.locator(action['selector'])
            if action['type'] == 'fill':
                element.fill(action['value'])
            elif action['type'] == 'click':
                element.click()
        print(page.locator('body').inner_text()[:4000])
        if plan.get('screenshot'):
            page.screenshot(path='/work/out/screenshot.png')


if __name__ == '__main__':
    main()
