"""只校验审核模型主动提供的有限加减核对项，不评估表达式或生成答复。"""

from collections import Counter
from decimal import Decimal
from fractions import Fraction
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


INSTRUCTIONS = (
    '只输出一个 JSON 对象，依次写 arithmetic、supported，否决时加 revision。'
    '先按 request 和适用的上轮条件独立核对 evidence，计算完再看最后的 answer。'
    '同单位、每个对象对应不同正文引用的直接取值或加减题，必须填写 arithmetic。'
    '按用户定义逐份计算目标量，不得用原始数字或候选答案代替。'
    '每个对象一行，label 用实际正文引用标签，terms 填正文的有符号数值项（减项取负），'
    'total 为其和。仅当题目要求最高与最低之差且答案报告该差额时填 spread。'
    '定性或不适用时 arithmetic 为 null，包括千分位、数字紧连英文字母等非独立十进制数。'
    'spread 只填依据正文算出的差额。另看 answer 中实际写出的数值，逐一对照，不能把算对视为候选答对。'
    '只有候选的数值、对象、方向、单位及其他要求全部正确时 supported 才为 true，此时不写 revision。'
    '任何不符都应设 supported 为 false，用 revision 提交符合用户格式和引用要求的完整修订。'
    '例如只问两组和的差额，候选写 3 而正文算出 4，必须否决并修订：'
    '{"arithmetic":{"rows":[{"label":"[T1]","terms":[8,4],"total":12},'
    '{"label":"[T2]","terms":[5,3],"total":8}],"spread":4},"supported":false,"revision":"4 [T1][T2]"}。'
    '修订中不得包含审核字段。不要写公式、分析过程或代码。'
)


def _bounded(value):
    if not (value == 0 or 1e-8 <= abs(value) <= 10**12):
        raise ValueError("核对数值超出范围")
    return value


_Number = Annotated[int | float, AfterValidator(_bounded)]


class _Row(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    label: str = Field(min_length=1, max_length=32)
    terms: list[_Number] = Field(min_length=1, max_length=16)
    total: _Number


def _numbers(text):
    # 只识别短十进制数，避免把对象编号、引用标号的一部分当作差额。
    tokens = "".join(c if c.isascii() and (c.isalnum() or c in "+-.,") else " " for c in text)
    for token in tokens.split():
        raw = token.strip(",").removesuffix(".")
        digits = raw[1:] if raw.startswith(("+", "-")) else raw
        if len(raw) <= 32 and digits.replace(".", "", 1).isdigit():
            yield Fraction(Decimal(raw))


class Arithmetic(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    rows: list[_Row] = Field(min_length=2, max_length=16)
    spread: _Number | None = None

    def consistent(self, sources, citation, answer):
        bodies = {s["citation_label"]: s["display_text"] for s in sources}
        labels = {row.label for row in self.rows}
        if len(labels) != len(self.rows) or not labels <= bodies.keys():
            return False
        if answer is not None and not labels <= set(citation["cited_labels"]):
            return False
        totals = []
        for row in self.rows:
            terms = [Fraction(str(n)) for n in row.terms]
            amounts = Counter(map(abs, _numbers(bodies[row.label])))
            total = sum(terms)
            if not Counter(map(abs, terms)) <= amounts or total != Fraction(str(row.total)):
                return False
            totals.append(total)
        if self.spread is None:
            return True
        spread = Fraction(str(self.spread))
        if spread != max(totals) - min(totals):
            return False
        if answer is None:
            return True
        for label in citation["cited_labels"]:
            answer = answer.replace(label, " ")
        return spread in _numbers(answer)
