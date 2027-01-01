"""在临时 PostgreSQL 库运行真实页面、API 与 Worker，只模拟模型列表和答复。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
from secrets import token_hex
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
import chat_browser as chat_ui
from sqlalchemy import create_engine, make_url, text
import uvicorn


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
HOST = '127.0.0.1'
API, WEB = 55447, 55448
BASE = f'http://{HOST}:{WEB}'


@contextmanager
def database():
    url = make_url(os.environ['TEST_POSTGRES_URL'])
    if url.host not in (HOST, 'localhost') or not url.port or not url.username or url.query:
        raise ValueError('需要指定本机隔离 PostgreSQL 的主机、端口及用户名')
    name = 'aiws_followup_e2e_' + uuid4().hex[:12]
    admin = create_engine(url.set(database='postgres'), isolation_level='AUTOCOMMIT')
    with TemporaryDirectory() as folder, admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            os.environ.update(APP_ENV='test', AUTH_SECRET_KEY=token_hex(32), SECRET_ENCRYPTION_KEY=token_hex(32),
                              POSTGRES_HOST=url.host, POSTGRES_PORT=str(url.port), POSTGRES_DB=name,
                              POSTGRES_USER=url.username, POSTGRES_PASSWORD=url.password or '',
                              AIWS_PERSONAL_FOLLOWUP='1', AIWS_PERSONAL_FOLLOWUP_LEARNING='0',
                              AIWS_PERSONAL_USER_ID='offline',
                              UPLOAD_DIR=folder, KNOWLEDGE_INDEX_DIR=folder)
            # 在导入应用前指定新库。迁移和测试仅操作刚刚创建的库。
            from app.core.database import engine
            from app.core.migrations import upgrade_database
            if engine.url.database != name or engine.url.host != url.host or engine.url.port != url.port:
                raise RuntimeError('测试连接与新库不符')
            upgrade_database(engine)
            yield
        finally:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    admin.dispose()


@contextmanager
def servers():
    from app.main import app
    from app.services.chat_provider_service import ChatProviderService

    for port in (API, WEB):
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((HOST, port))
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=API, log_level='warning'))
    thread = Thread(target=server.run, daemon=True)
    with (patch.object(ChatProviderService, 'list_models', return_value=['fixture']),
          patch.object(ChatProviderService, 'complete_chat') as model):
        thread.start()
        try:
            env = dict(os.environ, BACKEND_BASE_URL=f'http://{HOST}:{API}', NEXT_TELEMETRY_DISABLED='1')
            cmd = ['node', 'node_modules/next/dist/bin/next', 'start', '-H', HOST, '-p', str(WEB)]
            with subprocess.Popen(cmd, cwd=ROOT / 'frontend', env=env) as frontend:
                try:
                    deadline = time.monotonic() + 30
                    while thread.is_alive() and frontend.poll() is None and time.monotonic() < deadline:
                        with socket.socket() as probe:
                            if server.started and probe.connect_ex((HOST, WEB)) == 0:
                                yield model
                                return
                        time.sleep(.1)
                    raise RuntimeError('隔离服务未能启动，请检查前端构建和端口')
                finally:
                    frontend.terminate()
                    try:
                        frontend.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        frontend.kill()
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def seed():
    from app.core.database import SessionLocal
    from app.models.conversation import Conversation
    from app.models.project import Project
    from app.models.project_file import ProjectFile
    from app.models.user import User
    from app.repositories.user_repo import UserRepository
    from app.services.auth_service import AuthService

    tokens = {}
    with SessionLocal.begin() as db:
        for uid in ('offline', 'online'):
            user = User(id=uid, username=uid, email=uid + '@example.org')
            db.add(user)
            db.flush()
            db.add(Project(id=uid, user_id=uid, name='文档解析选型'))
            db.flush()
            db.add(Conversation(id=uid, user_id=uid, project_id=uid, title='选型记录', model_name='fixture'))
            db.add(ProjectFile(id=uid, user_id=uid, project_id=uid, file_name='发布记录.md',
                               storage_key=f'{uid}/releases.md', kind='text', parsed_text='初始资料'))
            tokens[uid] = AuthService(UserRepository(db)).create_access_token(user)
        db.add(Project(id='other', user_id='offline', name='其他工作区'))
    return tokens


def publish(uid, body):
    from app.core.config import settings
    from app.core.database import SessionLocal
    from app.models.project_file import ProjectFile
    from app.services.workspace_file_provenance import record_file_revision

    with SessionLocal.begin() as db:
        file = db.get(ProjectFile, uid, with_for_update=True)
        target = Path(settings.upload_dir) / file.storage_key
        target.parent.mkdir(exist_ok=True)
        target.write_text(body, encoding='utf-8')
        file.file_size = target.stat().st_size
        revision = record_file_revision(db, file, body, created_by='fixture')
        db.flush()
        return revision.id


async def stream(**options):
    """仅根据本轮正文和实际传入的条件生成候选。D4 刻意再次提议相同事件。"""
    from app.services.chat_provider_service import ChatStreamEvent

    payload = json.loads(options['messages'][1]['content'])
    source, criteria = payload['sources'][0], payload['criteria']
    body = source['text']
    cloud = '新增云端中文表格识别' in body and '允许联网' in criteria
    offline = '新增离线中文表格识别' in body and ('稳定版' not in criteria or '稳定版' in body)
    answer = dict(action='quiet', reason='本轮未达到提醒条件。', events=[])
    if cloud or offline:
        if cloud and '转载' in body:
            print('D4 受控误判：模拟模型把 1.2 转载再次判为值得提醒。', flush=True)
        version = '1.2' if cloud else '1.3-beta1' if '1.3-beta1' in body else '1.3'
        scope = '云端' if cloud else '离线'
        quote = '新增' + scope + '中文表格识别'
        answer = dict(action='notify', reason='新版本值得复测。', events=[dict(
            subject='解析器 A', version=version, fact=quote, condition=scope, impact='旧阻碍可能消除，尚未复测。',
            next_step='用旧样例核对表格列名。', evidence=[dict(label=source['label'], quote=body.splitlines()[0].split(' · ')[1])])])
    yield ChatStreamEvent('answer_delta', json.dumps(answer, ensure_ascii=False))
    yield ChatStreamEvent('provider_finish', data={'finish_reason': 'stop'})


def button(page, name):
    return page.get_by_role('button', name=name, exact=True)


def click_post(page, label, path):
    with page.expect_response(lambda r: r.request.method == 'POST' and urlsplit(r.url).path.endswith(path)) as reply:
        button(page, label).click()
    assert reply.value.ok, (label, reply.value.status)
    return reply.value.json()


def new_plan(page, track, *, followup=True):
    page.goto(BASE + '/chat?conversation=' + track['id'], wait_until='networkidle')
    # 等待输入建议返回，快速切到计划页会取消聊天页尚未完成的请求。
    with page.expect_response(lambda r: urlsplit(r.url).path.endswith('/tools/skill-recommendations')):
        page.get_by_placeholder('输入你的问题').fill(track['goal'])
    button(chat_ui.more_tools(page), '保存计划').click()
    dialog = page.get_by_role('dialog', name='保存计划')
    if followup:
        dialog.locator('select[name=delivery]').select_option('followup')
        dialog.get_by_text('选择输入文件', exact=True).click()
        dialog.locator('input[name=file]').check()
        for key in ('criteria', 'prior_decision'):
            dialog.locator(f'textarea[name={key}]').fill(track[key])
        expect(dialog.locator('input[name=network]')).to_have_count(0)
    button(dialog, '保存草稿并预览').click()
    expect(button(page, '确认并启用计划')).to_be_visible()
    if followup:
        expect(page.get_by_text('仅本人', exact=False).first).to_be_visible()
    click_post(page, '确认并启用计划', '/confirm')
    expect(button(page, '检查一次' if followup else '立即试跑')).to_be_enabled()


def check(page, uid, step, *, restored=False, unchanged=False):
    from app.core.database import SessionLocal
    from app.models.chat_run import ChatRun
    from app.models.personal import FollowupCheck
    from app.services.chat_run_worker import ChatRunWorker

    events = step['events']
    missing = any(event.get('error') for event in events) and not restored
    body = '' if missing else '\n'.join(e['source'] + ' · ' + e['text'] for e in events if e.get('text'))
    revision = None if unchanged else publish(uid, body)
    rid = click_post(page, '检查一次', '/run')['run_id']
    worker = ChatRunWorker(session_factory=SessionLocal, provider_factory=lambda: SimpleNamespace(stream_chat_events=stream))
    with ThreadPoolExecutor(max_workers=1) as pool:
        claimed = pool.submit(asyncio.run, worker.run_once('background')).result()
        assert claimed
    expected = 'quiet' if restored else step['expected']['action']
    with SessionLocal() as db:
        run = db.get(ChatRun, rid)
        result = db.get(FollowupCheck, rid)
        assert run.status == 'succeeded', run.error_code
        assert result.outcome == expected, (uid, step['at'], result.outcome, expected)
        assert run.model_attempts == int(not missing and not unchanged)
        if unchanged:
            from app.services.followup_service import UNCHANGED_REASON
            assert result.reason == UNCHANGED_REASON
        if uid == 'online' and '转载' in body:
            assert result.reason == '相同事实已经提醒、暂缓或处理。'
            print('D4 去重：乙已收到过同一事实，未新增建议。', flush=True)
        if expected == 'notify':
            assert result.events[0]['version'] == events[0]['version']
        if not missing and not unchanged:
            assert result.sources[0]['revision_id'] == revision
    expect(page.locator(f'a[href*="run={rid}"]')).to_be_visible()
    expect(button(page, '检查一次')).to_be_enabled()
    latest = page.locator('section[aria-label=跟进记录] article').first
    label = {'notify': '建议查看', 'quiet': '无需提醒', 'incomplete': '检查不完整'}[expected]
    expect(latest).to_contain_text(label)
    if expected == 'notify':
        page.reload(wait_until='networkidle')
        expect(latest).to_contain_text(label)
        latest.get_by_text('查看原文', exact=True).click()
        expect(latest.locator('blockquote')).to_have_text(events[0]['text'])
        expect(latest).to_contain_text(revision)
        for width in (390, 1440):
            page.set_viewport_size({'width': width, 'height': 960})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), width
        if uid == 'offline' and 'beta1' in body and os.getenv('FOLLOWUP_SCREENSHOT'):
            page.screenshot(path=os.environ['FOLLOWUP_SCREENSHOT'], full_page=True)
    print(uid, step['at'], expected, '资料未变，零模型调用' if unchanged else '', flush=True)
    return rid


def open_page(browser, token, errors):
    context = browser.new_context(viewport={'width': 1440, 'height': 960})
    context.add_cookies([dict(name='aiws_token', value=token, url=BASE, httpOnly=True, sameSite='Lax')])
    return observe(context.new_page(), errors)


def accept_dialog(dialog):
    dialog.accept()


def observe(page, errors):
    page.on('dialog', accept_dialog)
    page.on('console', lambda msg: errors.append(msg.text[:180]) if msg.type == 'error' else None)
    page.on('pageerror', lambda exc: errors.append(str(exc)[:180]))
    page.on('response', lambda r: errors.append(f'{r.status} {urlsplit(r.url).path}') if r.status >= 500 else None)
    page.set_default_timeout(15000)
    return page


def refocus(page, inbox):
    # 跨文档跳转会重置 Chromium 的焦点模拟，切换前在本轮页面关闭它。
    sessions = [tab.context.new_cdp_session(tab) for tab in (page, inbox)]
    for session in sessions:
        session.send('Emulation.setFocusEmulationEnabled', {'enabled': False})
    page.bring_to_front()
    inbox.evaluate("window.addEventListener('focus', event => window.trustedFocus = event.isTrusted, {once:true})")
    before = inbox.evaluate('() => [document.visibilityState, document.hasFocus()]')
    with inbox.expect_response(lambda r: urlsplit(r.url).path.endswith('/workspace/followups')) as response:
        inbox.bring_to_front()
        if before == ['visible', True]:
            # 只在无法区分焦点的 headless shell 中补发事件，完整 Chromium 使用真实的标签切换。
            inbox.evaluate("window.dispatchEvent(new FocusEvent('focus'))")
    assert response.value.ok, response.value.status
    trusted = inbox.evaluate('window.trustedFocus')
    if not before[1]:
        assert trusted
    print('待看页切换前状态', before, '真实焦点' if trusted else '显式事件', response.value.status, flush=True)
    for session in sessions:
        session.detach()


def exercise_suggestion(page, model, panel, condition, detail):
    label = '用模型提炼共同条件'
    expected = ['只看稳定版的识别改进。', '只看稳定版新增的中文表格识别。']
    result = dict(condition='只看稳定版的识别变化', quotes=['只看稳定版的识别改进', '只看稳定版新增的中文表格识别'])
    model.side_effect = [json.dumps(dict(condition=None, quotes=[])), json.dumps(result), json.dumps(result)]
    messages, requests = [], []

    def dismiss(dialog):
        messages.append(dialog.message)
        dialog.dismiss()

    def capture(request):
        if urlsplit(request.url).path.endswith('/methods/suggest'):
            requests.append(request.post_data_json)

    page.on('request', capture)
    expect(panel.locator('ol li')).to_have_text(expected)
    page.remove_listener('dialog', accept_dialog)
    page.once('dialog', dismiss)
    button(page, label).click()
    page.on('dialog', accept_dialog)
    assert '本计划使用的聊天模型' in messages[-1] and '费用' in messages[-1]
    assert all(text in messages[-1] for text in expected)
    model.assert_not_awaited()
    assert not requests
    # 模拟网关返回空数据，不能冒充模型明确弃答，更不能覆盖已有输入。
    page.route('**/methods/suggest?*', lambda route: route.fulfill(json=None, body='null'), times=1)
    button(page, label).click()
    expect(panel).to_contain_text('未能安全提炼')
    expect(condition).to_have_value(detail)
    click_post(page, label, '/methods/suggest')
    expect(panel).to_contain_text('未找到明确的共同条件')
    expect(condition).to_have_value(detail)
    click_post(page, label, '/methods/suggest')
    expect(panel).to_contain_text('建议 · ' + result['condition'])
    for i, quote in enumerate(result['quotes'], 1):
        expect(panel).to_contain_text(f'依据 {i} · {quote}')
    for width in (390, 1440):
        page.set_viewport_size({'width': width, 'height': 960})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), width
    expect(condition).to_have_value(detail)
    page.remove_listener('dialog', accept_dialog)
    page.once('dialog', dismiss)
    button(page, '采用建议').click()
    page.on('dialog', accept_dialog)
    expect(condition).to_have_value(detail)
    button(page, '放弃建议').click()
    expect(condition).to_have_value(detail)
    expect(button(page, '采用建议')).to_have_count(0)
    click_post(page, label, '/methods/suggest')
    button(page, '采用建议').click()
    expect(condition).to_have_value(result['condition'])
    assert model.await_count == 3 and len(requests) == 4
    for call in model.await_args_list:
        assert json.loads(call.kwargs['messages'][1]['content']) == expected
    assert all(set(payload) == {'expected_version', 'sources'} and len(payload['sources']) == 2
               and all(set(item) == {'run_id', 'version'} for item in payload['sources']) for payload in requests)
    page.remove_listener('request', capture)
    print('模拟模型已验证确认发送、取消、空响应、无共同条件、原文核对、放弃与采用。', flush=True)


def exercise_learning(page, second, model):
    """同次检查只可使用最新且未限制范围的纠正。仅在本进程显式开启学习。"""
    from app.core.database import SessionLocal
    from app.models.project_file import ProjectFile

    panel = page.locator('section[aria-label=个人方法]')
    expect(panel).to_have_count(0)
    os.environ['AIWS_PERSONAL_FOLLOWUP_LEARNING'] = '1'
    page.reload(wait_until='networkidle')
    expect(panel).to_have_count(0)

    local = page.get_by_role('checkbox', name='仅用于本计划，不用于提炼方法')
    editor = page.locator('textarea[name=criteria]')

    def revise(text, *, plan_only=None):
        button(page, '修改条件').first.click()
        editor.fill(text)
        assert local.is_checked() == (plan_only is False)
        if plan_only is not None:
            local.set_checked(plan_only)
        with page.expect_request(lambda r: urlsplit(r.url).path.endswith('/feedback')) as sent:
            updated = click_post(page, '保存条件', '/feedback')
        body = sent.value.post_data_json
        if plan_only is None:
            assert 'plan_only' not in body
        else:
            assert body['plan_only'] is plan_only
        latest = next(c for c in updated['checks'] if c['run_id'] == body['run_id'])['feedback'][-1]
        assert latest['criteria'] == text
        if plan_only:
            assert latest['plan_only'] is True
        else:
            assert 'plan_only' not in latest
        expect(editor).to_have_count(0)
        expect(page.get_by_text('提醒条件 · ' + text, exact=True)).to_be_visible()

    # 初始条件不是本人对这次检查的纠正，不能只改使用范围。
    button(page, '修改条件').first.click()
    local.check()
    button(page, '保存条件').click()
    expect(page.get_by_text('请修改完整提醒条件。', exact=False)).to_be_visible()
    button(page, '取消').click()
    revise('只看稳定版。')
    revise('只看稳定版的识别改进。')
    page.reload(wait_until='networkidle')
    expect(panel).to_have_count(0)
    check(page, 'online', second['steps'][4])
    current_text = '只看稳定版新增的中文表格识别。'
    revise(current_text)
    button(page, '修改条件').first.click()
    local.check()
    for width in (390, 1440):
        page.set_viewport_size({'width': width, 'height': 960})
        expect(local).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), width
    messages = []
    page.on('dialog', lambda dialog: messages.append(dialog.message))
    page.remove_listener('dialog', accept_dialog)
    page.once('dialog', lambda dialog: dialog.dismiss())
    button(page, '保存条件').click()
    page.on('dialog', accept_dialog)
    assert '引用旧版纠正的方法将失效' in messages[-1]
    expect(local).to_be_checked()
    button(page, '取消').click()
    revise(current_text, plan_only=True)
    page.reload(wait_until='networkidle')
    expect(page.get_by_text('· 仅用于本计划', exact=False)).to_be_visible()
    expect(panel).to_have_count(0)
    revise(current_text, plan_only=False)
    assert '可在本工作区选作提炼方法的来源' in messages[-1]
    panel.locator('summary').first.click()
    # 相近措辞仅用于找证据，预览必须留空共同条件。两类建议都不自动调用模型。
    calls = model.call_count
    tip = panel.locator('aside[aria-label=纠正建议]')
    expect(tip).to_contain_text("意思可能不同")
    click_post(page, "一起核对这两条", "/methods")
    expect(panel.get_by_role("textbox", name="共同条件")).to_have_value("")
    expect(button(page, "保存方法")).to_be_disabled()
    button(page, "放弃候选").click()
    revise("只看稳定版的识别改进。")
    expect(tip).to_contain_text("相同条件")
    page.remove_listener('dialog', accept_dialog)
    page.once('dialog', lambda dialog: dialog.dismiss())
    button(page, "带入重复条件预览").click()
    page.on('dialog', accept_dialog)
    expect(button(page, "保存方法")).to_have_count(0)
    click_post(page, "带入重复条件预览", "/methods")
    expect(panel.get_by_role("textbox", name="共同条件")).to_have_value("只看稳定版的识别改进。")
    button(page, "放弃候选").click()
    assert model.call_count == calls
    revise(current_text)
    expect(tip).to_contain_text("意思可能不同")
    choices = panel.get_by_role('checkbox')
    expect(choices).to_have_count(2)
    expect(panel).not_to_contain_text('只看稳定版。')
    expect(page.get_by_text('已被新修订替代', exact=False).first).to_be_visible()
    choices.nth(1).check()
    expect(button(page, '预览方法')).to_be_disabled()
    choices.first.check()
    click_post(page, '预览方法', '/methods')
    expect(panel).to_contain_text('候选方法 · 尚未保存')
    scope = panel.locator('select[name=scope]')
    condition = panel.get_by_role('textbox', name='共同条件')
    scope.select_option('custom')
    expect(button(page, '保存方法')).to_be_disabled()
    detail = '只提醒发布了公开复现步骤的变化。'
    condition.fill(detail)
    expect(panel).to_contain_text('随计划目标发给模型')
    scope.select_option('current')
    expect(condition).to_have_count(0)
    scope.select_option('custom')
    expect(condition).to_have_value('')
    condition.fill(detail)
    for width in (390, 1440):
        page.set_viewport_size({'width': width, 'height': 960})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), width
    button(page, '放弃候选').click()
    expect(button(page, '用于本计划')).to_have_count(0)
    click_post(page, '预览方法', '/methods')
    expect(scope).to_have_value('stable')
    expect(condition).to_have_count(0)
    steps = panel.locator('select[name=steps]')
    original = steps.input_value()
    alternate = next(option.get_attribute('value') for option in steps.locator('option').all()
                     if option.get_attribute('value') != original)
    steps.select_option(alternate)
    button(page, '恢复原选项').click()
    expect(steps).to_have_value(original)
    steps.select_option(alternate)
    scope.select_option('custom')
    condition.fill(detail)
    exercise_suggestion(page, model, panel, condition, detail)
    condition.fill(detail)
    saved = click_post(page, '保存方法', '/methods')
    method = saved['methods'][0]
    assert not saved['method_release_id'] and not method['in_use']
    assert method['selection']['steps'] == alternate
    assert method['selection']['user_condition'] == detail
    expect(panel).to_contain_text(detail)
    summary = panel.locator('summary').first
    current = panel.get_by_text('共同条件 · ' + detail, exact=True)
    summary.click()
    expect(current).to_have_count(0)
    summary.click()
    panel.get_by_text('来源 · 2 次检查', exact=True).click()
    expect(panel.locator('details details')).to_contain_text('只看稳定版的识别改进。')
    selected = click_post(page, '用于本计划', '/methods')
    assert detail in messages[-1] and '随计划目标发给模型' in messages[-1]
    assert selected['method_release_id'] == method['release_id']
    plan = selected['methods'][0]['in_use'][0]['title']
    expect(panel).to_contain_text('使用中的计划 · ' + plan)
    expect(current).to_have_count(0)
    # 详情读取失败时不展示旧操作，用户可重新读取，同时保留面板的展开状态。
    page.route('**/followup?*', lambda route: route.fulfill(body='null'), times=1)
    button(page, '刷新记录').click()
    expect(page.get_by_text('服务暂时不可用，请稍后重试。', exact=True)).to_be_visible()
    expect(button(page, '修改条件')).to_have_count(0)
    button(page, '刷新记录').click()
    expect(button(page, '停用此方法')).to_be_visible()
    expect(panel).to_contain_text('使用中的计划 · ' + plan)
    summary.click()
    expect(current).to_be_visible()
    expect(panel.get_by_text('其他限制继续适用', exact=False)).to_be_visible()
    for width in (390, 1440):
        page.set_viewport_size({'width': width, 'height': 960})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), width
    # 仅更名使旧来源无法核对，计划版本未变。手动刷新仍应立即移除已显示的条件。
    with SessionLocal.begin() as db:
        file = db.get(ProjectFile, 'online')
        previous_name = file.file_name
        file.file_name = '临时更名.md'
    button(page, '刷新记录').click()
    expect(summary).to_contain_text('需核对')
    expect(current).to_have_count(0)
    expect(panel).not_to_contain_text(detail)
    with SessionLocal.begin() as db:
        db.get(ProjectFile, 'online').file_name = previous_name
    button(page, '刷新记录').click()
    expect(current).to_be_visible()
    other_title = '第二份选型复核计划'
    new_plan(page, {**second, 'goal': other_title})
    expect(summary).to_contain_text('未使用')
    expect(current).to_have_count(0)
    summary.click()
    assert len(click_post(page, '用于本计划', '/methods')['methods'][0]['in_use']) == 2
    expect(button(page, '停用此方法')).to_be_visible()
    def switch_to(title):
        page.locator('a', has_text='全部计划').click()
        page.locator('.list > a.card', has_text=title).click()

    switch_to(plan)
    expect(current).to_be_visible()
    button(page, '修改条件').first.click()
    local.check()
    editor.fill('未保存的临时内容')
    switch_to(other_title)
    expect(panel).to_contain_text('已选用')
    expect(editor).to_have_count(0)
    switch_to(plan)
    expect(current).to_be_visible()
    button(page, '修改条件').first.click()
    expect(editor).to_have_value(current_text)
    expect(local).not_to_be_checked()
    button(page, '取消').click()
    summary.click()
    expect(current).to_have_count(0)
    expect(panel).to_contain_text(other_title)
    button(page, '编辑方法').click()
    expect(button(page, '保存新版本')).to_be_disabled()
    expect(condition).to_have_value(detail)
    condition.fill('只看兼容性复测结果。')
    expect(button(page, '保存新版本')).to_be_enabled()
    scope.select_option('stable')
    expect(condition).to_have_count(0)
    steps.select_option(original)
    updated = click_post(page, '保存新版本', '/methods')
    assert plan in messages[-1] and other_title in messages[-1] and '恢复常规跟进' in messages[-1]
    assert not updated['methods'][0]['in_use']
    assert 'user_condition' not in updated['methods'][0]['selection']
    expect(panel).not_to_contain_text(detail)
    assert not updated['method_release_id'] and updated['methods'][0]['release_id'] != method['release_id']
    click_post(page, '用于本计划', '/methods')
    rolled = click_post(page, '回退至 ' + method['version'], '/methods')
    assert plan in messages[-1] and not rolled['method_release_id']
    assert rolled['methods'][0]['release_id'] == method['release_id']
    expect(panel).to_contain_text(detail)
    click_post(page, '用于本计划', '/methods')
    assert not click_post(page, '停用此方法', '/methods')['method_release_id']
    click_post(page, '用于本计划', '/methods')
    expect(button(page, '停用此方法')).to_be_visible()
    os.environ['AIWS_PERSONAL_FOLLOWUP_LEARNING'] = '0'
    page.reload(wait_until='networkidle')
    expect(panel).to_have_count(0)
    # 写入后页面会复读跟进状态，等它读完再切换开关或关闭浏览器。
    with page.expect_response('**/followup?*') as refreshed:
        assert not click_post(page, '停用此方法', '/methods')['method_release_id']
    assert refreshed.value.ok and not refreshed.value.json()['learning_enabled']
    expect(button(page, '停用此方法')).to_have_count(0)
    os.environ['AIWS_PERSONAL_FOLLOWUP_LEARNING'] = '1'
    page.reload(wait_until='networkidle')
    panel.locator('summary').first.click()
    click_post(page, '用于本计划', '/methods')
    withdrawn = click_post(page, '撤回方法', '/methods')
    assert plan in messages[-1] and not withdrawn['method_release_id'] and not withdrawn['methods']
    expect(button(page, '预览方法')).to_be_visible()
    page.reload(wait_until='networkidle')
    expect(button(page, '用于本计划')).to_have_count(0)
    expect(current).to_have_count(0)
    # 引用被重新修订的纠正时必须明确停用，旧方法不会自动改用新来源。
    summary.click()
    choices.first.check()
    choices.nth(1).check()
    click_post(page, '预览方法', '/methods')
    scope.select_option('custom')
    condition.fill(detail)
    click_post(page, '保存方法', '/methods')
    click_post(page, '用于本计划', '/methods')
    expect(button(page, '停用此方法')).to_be_visible()
    revise(current_text, plan_only=True)
    expect(summary).to_contain_text('需核对')
    expect(panel).to_contain_text('请先停用此方法')
    expect(panel).not_to_contain_text(detail)
    expect(panel).not_to_contain_text(current_text)
    expect(button(page, '预览方法')).to_have_count(0)
    disabled = click_post(page, '停用此方法', '/methods')
    assert not disabled['method_release_id'] and not disabled['methods'][0]['available']
    assert not disabled['methods'][0]['sources']
    expect(summary).to_contain_text('未使用')
    revise(current_text, plan_only=False)
    expect(choices).to_have_count(2)
    expect(button(page, '用于本计划')).to_have_count(0)
    expect(panel).not_to_contain_text(detail)
    choices.first.check()
    choices.nth(1).check()
    click_post(page, '预览方法', '/methods')
    with page.expect_response('**/followup?*') as refreshed:
        fresh = click_post(page, '保存方法', '/methods')
    assert refreshed.value.ok and refreshed.value.json()['version'] == fresh['version']
    assert sum(m['available'] for m in fresh['methods']) == 1 and not fresh['method_release_id']
    expect(button(page, '用于本计划')).to_be_visible()
    print('仅本计划的纠正已验证范围切换、历史保留、旧来源失效和重新提炼。', flush=True)
    print('个人方法已验证不同检查、自定义条件预览和放弃、编辑保存、按计划启用、切换清空、回退、停用及撤回。', flush=True)


def exercise(browser, tokens, errors, model):
    dataset = json.loads((ROOT / 'backend/evals/personal_followup_v1.json').read_text(encoding='utf-8'))
    tracks = {t['id']: t for t in dataset['tracks']}
    first = tracks['offline']
    page = open_page(browser, tokens['offline'], errors)
    new_plan(page, first)
    plan_url = page.url
    home = page.locator('a', has_text='全部计划').get_attribute('href')
    inbox = observe(page.context.new_page(), errors)
    inbox.goto(BASE + home, wait_until='networkidle')
    pending = inbox.locator('section[aria-label=待看建议]')
    expect(pending).to_contain_text('当前工作区暂无待看建议。')
    page.bring_to_front()
    for day, step in enumerate(first['steps'], 1):
        rid = check(page, 'offline', step)
        if day == 2:
            check(page, 'offline', step, unchanged=True)
        if day == 3:
            print('D3 甲只接受离线识别，云端 1.2 未提醒。', flush=True)
        if day == 5:
            # 另一个标签页保持在列表上，重新聚焦必须出现刚生成的待看卡。
            refocus(page, inbox)
            alert = pending.locator(f'a[href*="run={rid}"]')
            expect(alert).to_contain_text('新版本值得复测。')
            alert.click()
            expect(inbox.locator('section[aria-label=跟进记录] article').first).to_contain_text('1.3-beta1')
            inbox.locator('a', has_text='全部计划').click()
            expect(alert).to_be_visible()
            page.bring_to_front()
            button(page, '修改条件').first.click()
            criteria = first['steps'][5]['feedback'][0]['criteria']
            page.locator('textarea[name=criteria]').fill(criteria)
            page.locator('input[name=plan_only]').check()
            click_post(page, '保存条件', '/feedback')
            page.reload(wait_until='networkidle')
            expect(page.get_by_text(criteria, exact=False).first).to_be_visible()
            refocus(page, inbox)
            expect(pending).to_contain_text('当前工作区暂无待看建议。')
            print('D5 甲收到 1.3-beta1 建议后改为只看稳定版，旧建议退出待看。', flush=True)
            page.bring_to_front()
        elif day == 6:
            expect(page.get_by_text('检查不完整', exact=False).first).to_be_visible()
            check(page, 'offline', step, restored=True)
            expect(button(page, '已处理')).to_have_count(0)
            print('D6 资料中断，检查不完整。恢复后重查，1.3-beta2 未提醒。', flush=True)
    expect(page.get_by_text('保留测试版的断网能力', exact=False).first).to_be_visible()
    useful = click_post(page, '有用', '/feedback')
    assert useful['checks'][0]['pending']
    refocus(page, inbox)
    expect(pending.locator(f'a[href*="run={rid}"]')).to_be_visible()
    page.bring_to_front()
    handled = click_post(page, '已处理', '/feedback')
    assert not handled['checks'][0]['pending']
    expect(page.get_by_text('待看', exact=True)).to_have_count(0)
    inbox.bring_to_front()
    with inbox.expect_response(lambda r: urlsplit(r.url).path.endswith('/workspace/followups')) as response:
        button(inbox, '刷新').click()
    assert response.value.ok, response.value.status
    expect(pending).to_contain_text('当前工作区暂无待看建议。')
    inbox.close()
    page.bring_to_front()
    click_post(page, '暂停计划', '/pause')
    click_post(page, '恢复计划', '/resume')
    click_post(page, '停止跟进', '/cancel')
    expect(page.get_by_text('已停止触发', exact=False)).to_be_visible()
    page.reload(wait_until='networkidle')
    expect(page.get_by_text('已停止触发', exact=False)).to_be_visible()
    expect(button(page, '检查一次')).to_have_count(0)
    expect(page.locator('section[aria-label=跟进记录] article').first).to_contain_text('1.3')
    print('D7 甲查看并处理 1.3 稳定版建议，停止跟进，刷新后仍已停止。', flush=True)
    page.goto(plan_url.replace('project_id=offline', 'project_id=other'), wait_until='networkidle')
    expect(page.get_by_text('当前范围内没有该计划。')).to_be_visible()
    expect(page.get_by_text('查看原文', exact=True)).to_have_count(0)
    new_plan(page, first, followup=False)
    expect(button(page, '检查一次')).to_have_count(0)
    expect(page.locator('section[aria-label=个人方法]')).to_have_count(0)
    click_post(page, '暂停计划', '/pause')
    click_post(page, '恢复计划', '/resume')
    expect(button(page, '立即试跑')).to_be_enabled()
    expect(page.get_by_text('仅手动触发', exact=False)).to_be_visible()
    page.context.close()

    # 用独立账号和工作区读取同一批虚构文本。切换只在当前测试进程生效。
    other = open_page(browser, tokens['online'], errors)
    other.goto(plan_url, wait_until='networkidle')
    expect(other.get_by_role('heading', name='任务中心')).to_be_visible()
    expect(other.get_by_text(first['criteria'], exact=False)).to_have_count(0)
    expect(other.get_by_role('link', name='定时计划')).to_have_count(0)
    other.goto(BASE + '/chat?conversation=online', wait_until='networkidle')
    expect(button(chat_ui.more_tools(other), '保存计划')).to_have_count(0)
    os.environ['AIWS_PERSONAL_USER_ID'] = 'online'
    second = tracks['online']
    new_plan(other, second)
    for day, step in enumerate(second['steps'][:4], 1):
        check(other, 'online', step)
        if day == 3:
            print('D3 乙接受云端稳定版，收到同一份 1.2 公告的建议。', flush=True)
    expect(button(other, '已处理')).to_have_count(1)
    exercise_learning(other, second, model)
    other.context.close()


def main():
    errors = []
    demo = os.getenv('FOLLOWUP_DEMO') == '1'
    with database():
        tokens = seed()
        with servers() as model, sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=not demo, slow_mo=300 if demo else 0,
                                                 executable_path=os.getenv('LAB_CHROMIUM'))
            try:
                exercise(browser, tokens, errors, model)
            finally:
                browser.close()
    assert not errors, errors
    print('真实浏览器与隔离 API、Worker、PostgreSQL 回放通过，控制台错误为 0。')


if __name__ == '__main__':
    main()
