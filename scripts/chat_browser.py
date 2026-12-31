"""真实浏览器验收共用的聊天控件操作。"""

import re

from playwright.sync_api import Locator, Page, expect


def workspace(page: Page) -> Locator:
    return page.get_by_role("combobox", name=re.compile(r"^(选择工作区|Select workspace)$"))


def more_tools(page: Page) -> Locator:
    name = re.compile(r"^(更多工具|More tools)$")
    panel = page.get_by_role("group", name=name)
    if not panel.is_visible():
        page.get_by_role("button", name=name).click()
    expect(panel).to_be_visible()
    return panel


def close_tools(page: Page) -> None:
    panel = page.get_by_role("group", name=re.compile(r"^(更多工具|More tools)$"))
    if panel.is_visible():
        page.keyboard.press("Escape")
    expect(panel).to_be_hidden()


def skill_option(page: Page, key: str) -> Locator:
    panel = more_tools(page)
    summary = panel.get_by_test_id("skill-selector")
    expect(summary).to_be_visible(timeout=30_000)
    expect(summary).to_be_enabled()
    if not summary.evaluate("el => el.closest('details').open"):
        summary.click()
    option = panel.get_by_test_id(f"skill-option-{key}")
    expect(option).to_be_visible(timeout=30_000)
    return option


def select_skill(page: Page, key: str, name: str | None = None) -> None:
    option = skill_option(page, key)
    label = name or option.inner_text().splitlines()[0].strip()
    option.click()
    expect(option).to_have_attribute("aria-pressed", "true")
    close_tools(page)
    expect(page.locator(".chat-selection").get_by_role("button", name=label, exact=True)).to_be_visible()


def enable_tools(page: Page) -> None:
    toggle = more_tools(page).get_by_role("button", name=re.compile(r"^(工具调用|Tools)"))
    if toggle.get_attribute("aria-pressed") == "false":
        toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    close_tools(page)


def send_and_wait(page: Page, timeout: int, *, require_done: bool = False) -> None:
    """只等待本轮助手回复，避免把上一轮的操作按钮误作完成信号。"""
    send = page.get_by_role("button", name=re.compile(r"^(发送消息|Send)$"))
    expect(send).to_be_enabled(timeout=10_000)
    answers = page.locator("article.message-assistant")
    current = answers.nth(answers.count())
    with page.expect_request(
        lambda r: r.method == "POST" and r.url.rstrip("/").endswith("/api/backend/chat/runs"),
        timeout=10_000,
    ):
        send.click()
    expect(current.get_by_role("button", name=re.compile(r"^(复制回答|Copy answer)$"))).to_be_visible(timeout=timeout)
    expect(send).to_be_visible()
    if require_done:
        # 只有 done 状态才渲染导出链接。失败和取消同样有复制按钮，不能单独依靠它判断成功。
        expect(current.get_by_role("link", name=re.compile(r"^(导出回答|Export answer)$"))).to_be_visible()
