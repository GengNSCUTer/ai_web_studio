"""只约束评测器的外发请求，不改产品规划、工具和生成预算。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class EvaluationBudget:
    max_requests: int | None = None
    max_request_bytes: int = 20_000

    def __post_init__(self):
        if self.max_requests is not None and (type(self.max_requests) is not int or self.max_requests <= 0):
            raise ValueError("显式请求上限须为正整数")
        if type(self.max_request_bytes) is not int or not 1 <= self.max_request_bytes <= 131_072:
            raise ValueError("单次请求字节数须在 1 至 131072 之间")

    def refusal(self, sent, size):
        if size > self.max_request_bytes:
            return "request_size"
        if self.max_requests is not None and sent >= self.max_requests:
            return "request_count"
        return None


PRESETS = {"standard": EvaluationBudget(), "legacy": EvaluationBudget(7), "extended": EvaluationBudget(16, 65_536)}


def add_budget_arguments(parser):
    parser.add_argument("--budget", choices=PRESETS, default="standard", help="仅调整评测器外发上限")
    parser.add_argument("--max-requests", type=int, help="显式指定每题请求上限，默认不按次数截断")
    parser.add_argument("--max-request-bytes", type=int, help="覆盖单次请求字节上限（1–131072）")


def parse_budget(args):
    preset = PRESETS[args.budget]
    return EvaluationBudget(preset.max_requests if args.max_requests is None else args.max_requests,
                            preset.max_request_bytes if args.max_request_bytes is None else args.max_request_bytes)
