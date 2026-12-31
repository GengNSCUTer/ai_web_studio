"""只约束评测器的外发请求，不改产品规划、工具和审核预算。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class EvaluationBudget:
    max_requests: int = 7
    max_request_bytes: int = 20_000

    def __post_init__(self):
        if type(self.max_requests) is not int or not 1 <= self.max_requests <= 32:
            raise ValueError("每题请求数须在 1 至 32 之间")
        if type(self.max_request_bytes) is not int or not 1 <= self.max_request_bytes <= 131_072:
            raise ValueError("单次请求字节数须在 1 至 131072 之间")

    def refusal(self, sent, size):
        if size > self.max_request_bytes:
            return "request_size"
        if sent >= self.max_requests:
            return "request_count"
        return None


PRESETS = {"legacy": EvaluationBudget(), "extended": EvaluationBudget(16, 65_536)}


def add_budget_arguments(parser):
    parser.add_argument("--budget", choices=PRESETS, default="legacy", help="仅调整评测器外发上限")
    parser.add_argument("--max-requests", type=int, help="覆盖每题请求上限（1–32）")
    parser.add_argument("--max-request-bytes", type=int, help="覆盖单次请求字节上限（1–131072）")


def parse_budget(args):
    preset = PRESETS[args.budget]
    return EvaluationBudget(preset.max_requests if args.max_requests is None else args.max_requests,
                            preset.max_request_bytes if args.max_request_bytes is None else args.max_request_bytes)
