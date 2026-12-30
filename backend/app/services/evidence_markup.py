"""证据正文与回答共用的 Markdown 围栏、反引号及引用标号读取。"""


def backtick_runs(text: str):
    cursor = 0
    while (start := text.find("`", cursor)) >= 0:
        cursor = start + 1
        while cursor < len(text) and text[cursor] == "`":
            cursor += 1
        yield start, cursor


def fenced_lines(text: str):
    """返回各行和所在围栏的起点，闭合行也属于代码块。"""
    opened_at = None
    fence = ""
    cursor = 0
    for line in text.splitlines(keepends=True):
        body = line.lstrip(" ")
        if len(line) - len(body) <= 3 and body.startswith(("```", "~~~")):
            if opened_at is None:
                opened_at = cursor
                fence = body[:len(body) - len(body.lstrip(body[0]))]
            elif body.startswith(fence) and not body.lstrip(fence[0]).strip():
                yield line, opened_at, True
                opened_at = None
                cursor += len(line)
                continue
        yield line, opened_at, False
        cursor += len(line)


def citation_spans(text: str, *, answer=False):
    """服务端只用标准标签，审核回答时另接受大小写、空白及前导零。"""
    start = None
    for index, char in enumerate(text):
        if char == "[":
            start = None if answer and index and text[index - 1] == "\\" else index
        elif char == "]" and start is not None:
            token = text[start + 1:index]
            left, start = start, None
            if answer:
                token = token.upper()
            if not token.startswith(("KB", "T")):
                continue
            kind = "KB" if token.startswith("KB") else "T"
            number = token[len(kind):]
            if answer:
                number = number.lstrip()
                if len(number) > 9:
                    continue
            if number.isdecimal():
                yield left, index + 1, f"[{kind}{int(number)}]" if answer else text[left:index + 1]


def is_citation_label(text: str) -> bool:
    if not isinstance(text, str) or len(text) > (13 if text.startswith("[KB") else 12):
        return False
    return next(citation_spans(text), None) == (0, len(text), text)
