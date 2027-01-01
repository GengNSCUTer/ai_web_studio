"""只在读取个人方法时，按最新授权纠正生成一个供本人核对的候选。"""

from sqlalchemy import select

from app.models.plugin import PluginPublication
from app.schemas.schedule import MethodSelection
from app.services.memory_extraction_policy import REDACTED


def _safe_condition(text):
    # 只比较能原样展示、可由本人选作共同条件的完整文字。脱敏占位符不能代表相同证据。
    if REDACTED in text or "***" in text:
        return False
    try:
        MethodSelection(scope="custom", steps="evidence", exception="uncertain", user_condition=text)
    except ValueError:
        return False
    return True


def _pairs(text):
    return set(zip(text, text[1:]))


def _related(anchor, others):
    # 相邻字符重合仅用于找同计划的一条相关记录。不能由此推断语义一致、否定关系或适用期限。
    pairs = _pairs(anchor["criteria"])
    best, score = None, 0
    for row in others:
        if row["task_id"] != anchor["task_id"] or not _safe_condition(row["criteria"]):
            continue
        other = _pairs(row["criteria"])
        overlap = len(pairs & other)
        if overlap >= 3 and (similarity := 2 * overlap / (len(pairs) + len(other))) >= 0.4 and similarity > score:
            best, score = row, similarity
    return best


def recommend(db, task, state, corrections, methods):
    if state.method_release_id or task.status != "active" or len(corrections) < 2:
        return None
    # 只取当前计划仍在使用的最新纠正，避免从旧条件推断本人现在的意图。
    anchor = next((row for row in corrections if row["task_id"] == task.id
                   and row["version"] == state.review_from_version), None)
    if not anchor or anchor["criteria"] != state.criteria or not _safe_condition(state.criteria):
        return None

    # 只查本项目引用，不取旧版方法正文。撤回或回退也不自动重新推荐曾经采用的修订。
    publications = db.scalars(select(PluginPublication.followup_sources).where(
        PluginPublication.user_id == task.user_id, PluginPublication.followup_project_id == task.project_id))
    used = {(ref["run_id"], ref["version"]) for pub in publications if pub for ref in pub["sources"]}
    if (anchor["run_id"], anchor["version"]) in used:
        return None
    others = [row for row in corrections if row["run_id"] != anchor["run_id"]
              and (row["run_id"], row["version"]) not in used]
    matches = [row for row in others if row["criteria"] == state.criteria][:7]
    # 已有可用的本人自定义条件优先。只提示查看具体版本，不能直接绑定。
    existing = next((m for m in methods if m["available"]
                     and m["selection"].get("user_condition") == state.criteria), None)
    if existing:
        return dict(kind="reuse", release_id=existing["release_id"])
    if matches:
        kind, rows = "repeat", [anchor, *matches]
    elif related := _related(anchor, others):
        kind, rows = "related", [anchor, related]
    else:
        return None
    return dict(kind=kind, sources=[dict(run_id=row["run_id"], version=row["version"]) for row in rows])
