"""集中解释 LangGraph 保存器的通道与任务写入。未知结构不能被当作空回执。"""

from langgraph.graph import START


def _reject():
    from app.services.chat_tool_runtime import ChatToolStateUnavailable
    raise ChatToolStateUnavailable("无法识别工具图检查点布局，拒绝重放")


def channels(saved):
    checkpoint = getattr(saved, "checkpoint", None)
    values = checkpoint.get("channel_values") if isinstance(checkpoint, dict) else None
    if not isinstance(values, dict):
        _reject()
    return values


def initial_input(saved):
    initial = channels(saved).get(START)
    if not isinstance(initial, dict):
        _reject()
    return initial


def planning_id(saved, round_index):
    values = channels(saved)
    if values.get("round_index") != round_index or "branch:to:plan" not in values:
        return None
    identity = saved.checkpoint.get("id")
    if not isinstance(identity, str) or not identity:
        _reject()
    return identity


def task_returns(saved, *, round_index=None):
    writes = getattr(saved, "pending_writes", None)
    if not isinstance(writes, (list, tuple)):
        _reject()
    for write in writes:
        if not isinstance(write, (list, tuple)) or len(write) != 3 or not isinstance(write[1], str):
            _reject()
        _, channel, reply = write
        if channel != "__return__":
            continue
        if not isinstance(reply, dict):
            _reject()
        if round_index is not None:
            key = reply.get("key")
            if not isinstance(key, (list, tuple)) or not key or type(key[0]) is not int:
                _reject()
            if key[0] != round_index:
                continue
        yield reply
