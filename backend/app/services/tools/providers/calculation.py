"""有界精确算术。每个操作只接受数值或已经算出的步骤编号。"""

from fractions import Fraction
from math import ceil, floor

from app.services.tools.observation_projection import PlannerObservationProjection
from app.services.tools.schemas import ExternalSource, ToolExecutionFeedbackError


def _bounded(x: Fraction) -> Fraction:
    # 先约分再检查，每次二元运算的两个输入均有界，重复平方也不会耗尽资源。
    if max(x.numerator.bit_length(), x.denominator.bit_length()) > 512:
        raise ToolExecutionFeedbackError("精确分子或分母过大，请缩小数值范围。")
    return x


def _operand(raw, previous):
    if isinstance(raw, str) and len(raw) <= 64:
        if raw.startswith("@") and raw[1:].isascii() and raw[1:].isdigit() and len(raw) <= 3:
            index = int(raw[1:])
            if 1 <= index <= len(previous):
                return previous[index - 1]
        digits = raw.removeprefix("-").replace(".", "", 1)
        if digits.isascii() and digits.isdigit():
            return _bounded(Fraction(raw))
    elif type(raw) in (int, float) and -10**30 <= raw <= 10**30:
        return _bounded(Fraction(str(raw)))
    raise ToolExecutionFeedbackError("操作数须为有限十进制数或已完成步骤的 @序号。")


def _operation(op, values):
    value, *rest = values
    if op in ("add", "subtract", "multiply", "divide"):
        for operand in rest:
            if op == "add":
                value += operand
            elif op == "subtract":
                value -= operand
            elif op == "multiply":
                value *= operand
            else:
                value /= operand
            _bounded(value)
        return value
    if len(values) == 2:
        ratio = value / rest[0]
        if op == "percent":
            return _bounded(ratio * 100)
        if op == "floor_divide":
            return _bounded(Fraction(floor(ratio)))
        if op == "ceil_divide":
            return _bounded(Fraction(ceil(ratio)))
    raise ToolExecutionFeedbackError("百分比、向上或向下整除需要两个操作数。")


def _format(value, places):
    if places is None:
        # 分母只有 2、5 因子且小数位较短时才转十进制，否则按分数原样返回。
        scale = 1
        places = 0
        while scale % value.denominator and places < 18:
            scale *= 10
            places += 1
        if scale % value.denominator:
            return value, str(value)
    scale = 10**places
    scaled = floor(abs(value) * scale + Fraction(1, 2))
    if value < 0:
        scaled = -scaled
    digits = str(abs(scaled)).zfill(places + 1)
    text = digits[:-places] + "." + digits[-places:] if places else digits
    return _bounded(Fraction(scaled, scale)), ("-" if scaled < 0 else "") + text


async def compute(*, definition, call, api_key):
    # 调用层按清单校验。运算入口也限制次数与指数，避免直接调用绕开资源上限。
    steps = call.arguments["steps"]
    if not 1 <= len(steps) <= 16:
        raise ToolExecutionFeedbackError("请提交 1 到 16 个计算步骤。")
    previous, results = [], []
    for index, step in enumerate(steps, 1):
        places = step.get("places", 0)
        if type(places) is not int or not 0 <= places <= 18 or not 2 <= len(step["operands"]) <= 64:
            raise ToolExecutionFeedbackError("请使用 2 到 64 个操作数，保留 0 到 18 位小数。")
        op = step["op"]
        values = [_operand(item, previous) for item in step["operands"]]
        try:
            value = _operation(op, values)
        except ZeroDivisionError:
            raise ToolExecutionFeedbackError("除数不能为零。") from None
        value, text = _format(value, step.get("places"))
        unit = step.get("unit", "")
        if op == "percent":
            if unit not in ("", "%", "％"):
                raise ToolExecutionFeedbackError("百分比的单位只能是 %。")
            unit = "%"
        if len(unit) > 12 or any(not (c.isalnum() or c in "/²³%℃·¥$") for c in unit):
            raise ToolExecutionFeedbackError("单位只接受简短的计量符号。")
        previous.append(value)
        results.append(f"@{index}={text}{unit}")
    summary = "，".join(results)
    # 规划投影会截短长标量。不能将数字前缀当作结果，过长时只投影最后一步。
    limit = PlannerObservationProjection.MAX_FACT_VALUE_CHARS
    if len(text) > limit:
        raise ToolExecutionFeedbackError("结果位数过多，请指定所需小数位或缩小数值。")
    source = ExternalSource("calculation", definition.provider, definition.display_name,
                            "根据所给数值计算，单位由调用者标注。" + summary,
                            metadata={"results": summary if len(summary) <= limit else "仅显示末步",
                                      "value": text, "unit": unit})
    return [source], {}
