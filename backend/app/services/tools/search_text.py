"""工具目录与历史产物共用的检索文本分段。"""

from itertools import groupby


def search_segments(value: str):
    """保留连续汉字、ASCII 单词的边界，调用方决定单字和停用词策略。"""
    def script(char):
        if 0x4E00 <= ord(char) <= 0x9FFF:
            return "han"
        if char.isascii() and (char.isalnum() or char == "_"):
            return "word"
        return None

    for kind, chars in groupby(value, script):
        if kind:
            yield kind, "".join(chars)
