"""按父运行隔离、带版本和任务归属的只读协作。参考 DeepSeek Harness 的 team 与 subagent。"""

from copy import deepcopy
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.secret_service import SecretService
from app.services.tools.plan_input import AgentAction, AgentDecisionInput, CallId
from app.services.tools.validation import ToolSchemaValidationError


class Assignment(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    op: Literal["delegate", "continue", "reassign", "cancel", "status"]
    id: CallId
    member: CallId | None = None
    goal: str = Field(default="", max_length=600)
    depends_on: list[CallId] = Field(default_factory=list)
    file_ids: list[CallId] = Field(default_factory=list)
    resources: list[Literal["knowledge"]] = Field(default_factory=list, max_length=1)


class TeamDecisionInput(AgentDecisionInput):
    action: Literal[AgentAction, "team"]
    version: int | None = Field(default=None, ge=0)
    tasks: list[Assignment] = Field(default_factory=list)


INSTRUCTIONS = (
    '\n用户已选择自主协作。你负责协调，首轮先判断哪些子问题可以独立完成。'
    '若有多个独立问题、实体或来源需要分别检索核查，优先用 team 同批分派不同成员，各自追查证据。'
    '单项查证、强依赖的连续步骤可自行处理。遇到冲突或僵局时可让成员从另一角度核实。避免重复分工。'
    '例如同时需要查明事件经过和核对另一份报告中的统计口径时，首轮可以输出 '
    '{"action":"team","version":0,"tasks":['
    '{"op":"delegate","id":"t1","member":"A","goal":"查明事件经过并定位原文"},'
    '{"op":"delegate","id":"t2","member":"B","goal":"核对报告中的统计口径并定位原文"}]}。'
    '按实际任务决定分工数量与目标。原生模式用 agent_control。按 team.version 提交，可同时声明父 requirements。'
    '任务 ID 唯一，依赖用 depends_on 指定任务 ID，依赖须完成。每个成员独立多轮只读 list/search/read，file_ids 为空时继承原问题许可范围，'
    '非空只取交集。不要授予额外文件。不要在目标或名称中复制正文或凭据。'
    '上游换人或继续后，dependency_changed 表示旧尝试失效，dependency_revoked 表示上游取消或失权。'
    '可显式继续、重派或取消受影响任务，不能沿用旧结论。previous_reads 是父级待核验的历史读页。'
    '已有任务可按 id 用 continue + goal 传新指引，reassign + 新 member + goal 重派，cancel 中止或 status 查看。'
    '定向传递已读定位用 relay，双方须同时运行，在各自 goal 写清谁发谁查。'
    '共享查证待办供其他成员主动认领。选择这种协作时，在寻源者 goal 明确要求搜索后用 create 发布命中再 finish，'
    '在另一成员的 goal 明确要求先 claim 接单、独立查读原文、用 complete 登记完成再 finish。'
    '可让核查任务通过 depends_on 等寻源任务完成。team.work 中 ready 项也可用 continue 或 delegate'
    '召集范围相符且与创建者不同的成员查阅 member.work。completed 仍需父级核实。'
    'exchanges 用 T1、T2 等任务顺序号标注交叉核对。delivered 只表示对方规划已收到，未确认时可另行安排核对。'
    'team 中 locators 是待核实线索，不能作为证据。按 file_id 用父工具读取核验后方可引用，失败或有缺项换路处理。\n'
)


def seal(run_id, board):
    # 随机密文可能碰巧含有密钥前缀，十六进制使检查点文本脱敏不会误改密文。
    return SecretService().encrypt(json.dumps([run_id, board], ensure_ascii=False)).encode().hex()


def unseal(run_id, data):
    from app.services.chat_tool_runtime import ChatToolStateUnavailable

    try:
        data = bytes.fromhex(data).decode("ascii")
    except (TypeError, ValueError):
        raise ChatToolStateUnavailable("协作任务无法恢复") from None
    if data.startswith(SecretService.PREFIX):
        raw = SecretService().decrypt(data)
        if raw:
            owner, board = json.loads(raw)
            if owner == run_id:
                return board
    raise ChatToolStateUnavailable("协作任务与当前运行不匹配")


def _verify_history(board, addresses, tasks):
    """仅为审核保留旧尝试的实收记录，不把旧定位或成员名称送入公开事件。"""
    allowed = {row["id"] for row in tasks if row["status"] != "cancelled" and row["reason"] != "access_denied"}
    for item in board.get("exchanges", ()):
        sender, recipient = item["sender"], item["recipient"]
        # 旧检查点没有独立查读回执，保持旧投影，不能补造或改变恢复时的严格比较。
        if (type(item.get("recipient_read")) is not bool or item["purpose"] != "verify"
                or not item["delivered"] or sender["id"] == recipient["id"]
                or sender["member"] == recipient["member"]):
            continue
        pair = (sender, recipient)
        if any(a["id"] not in allowed or type(a["attempt"]) is not int
               or not 0 < a["attempt"] <= addresses[a["id"]]["attempt"]
               or a["attempt"] == addresses[a["id"]]["attempt"] and a != addresses[a["id"]] for a in pair):
            continue
        if any(a["attempt"] < addresses[a["id"]]["attempt"] for a in pair):
            yield dict(sender=sender["id"], sender_attempt=sender["attempt"],
                       recipient=recipient["id"], recipient_attempt=recipient["attempt"],
                       recipient_read=item["recipient_read"])


def project(board):
    # 模型自取的名称也可能含有私密内容，公开界面只显示稳定的顺序编号。
    ids = {row["id"]: f"T{i}" for i, row in enumerate(board["tasks"], 1)}
    members = board["members"]
    public = {"version": board["version"], "tasks": [
        dict(id=ids[row["id"]], member=f"M{members.index(row['member']) + 1}",
             depends_on=[ids[key] for key in row["depends_on"]], status=row["status"],
             attempt=row["attempt"], reason=row["reason"], evidence_count=len(parent_refs(row)))
        for row in board["tasks"]]}
    addresses = {row["id"]: {key: row[key] for key in ("id", "member", "attempt")} for row in public["tasks"]}
    completed = [addresses[r["id"]] for r in public["tasks"] if r["status"] == "completed"]
    if history := list(_verify_history(board, addresses, public["tasks"])):
        public["verify_history"] = history
    for row, private in zip(public["tasks"], board["tasks"], strict=True):
        if row["status"] != "cancelled" and (pending := private.get("pending_verifications")):
            row["pending_verify_count"] = len(pending)
        if count := private.get("recheck_read_count"):
            row["recheck_read_count"] = count
        address = addresses[row["id"]]
        sent = [m for m in board.get("exchanges", ()) if m["sender"] == address]
        received = [m for m in board.get("exchanges", ()) if m["recipient"] == address and m["delivered"]]
        if sent or received:
            row.update(sent_count=len(sent), delivered_count=len(received),
                       unconfirmed_count=sum(not m["delivered"] for m in sent))
            if address in completed:
                row["peer_read_count"] = sum(m["sender"] in completed and m.get("peer_read", False)
                                             for m in received)
    return public


def public_board(run):
    from app.services.agent_team.work import review_counts
    from app.services.chat_tool_runtime import ChatToolStateUnavailable
    from app.services.tools.run_policy import resolve_tool_run_policy

    progress = json.loads(run.tool_progress_json or "{}")
    board = progress.get("team", {"version": 0, "tasks": []})
    result = {"version": board["version"], "tasks": [
        {key: row[key] for key in ("id", "member", "depends_on", "status", "reason", "attempt", "evidence_count",
                                       "sent_count", "delivered_count", "unconfirmed_count", "peer_read_count",
                                       "pending_verify_count", "recheck_read_count") if key in row}
        for row in board["tasks"]]}
    if "team_receipt" in progress:
        # 回执缺失或解密失败不妨碍用户查看进度和取消任务。终审仍单独严格验证。
        try:
            limit = resolve_tool_run_policy("auto").max_total_tool_calls
            counts = review_counts(run.id, progress, board["tasks"], limit, public=True)
        except (ChatToolStateUnavailable, KeyError, TypeError, ValueError):
            counts = {}
        if counts:
            result["work_counts"] = counts
    return result


def _continue_options(board, public, limit):
    if limit <= 0:
        return {}
    rows = {row["id"]: row for row in board["tasks"]}
    ready = {key for key, row in rows.items() if row["status"] == "completed"}
    checks = {row["id"] for row, status in zip(board["tasks"], public, strict=True)
              if row["status"] in {"completed", "failed"} and row["reason"] != "access_denied"
              and any(item["sender"]["member"] != status["member"] for item in row.get("pending_verifications", ()))}
    # 同批可先继续上游，再让依赖它的旧尝试重新取证。普通失败、取消和失权不能解锁后代。
    repairs = []
    for row in _dependency_order(rows):
        if len(repairs) >= limit:
            break
        if (row["status"] == "failed" and row["reason"] == "dependency_changed"
                and row["depends_on"] and ready.issuperset(row["depends_on"])):
            repairs.append(row["id"])
            ready.add(row["id"])

    def option(keys):
        tasks = []
        for key in keys:
            goal = "上游已变更，请按原目标依据最新上游线索重新核实。" if key in repairs else ""
            if key in checks:
                goal += "请独立查读 member.rechecks 中的原文区间，核实后结束，不重复发送。"
            tasks.append(dict(op="continue", id=key, goal=goal))
        return dict(action="team", version=board["version"], tasks=tasks)

    # 核对与修复分开供父级选择，不能假设另一选项也会执行。
    verify = [key for key, row in rows.items() if key in checks and row["reason"] != "dependency_changed"
              and all(rows[parent]["status"] == "completed" for parent in row["depends_on"])][:limit]
    return {name: option(keys) for name, keys in (("continue_option", verify), ("repair_option", repairs)) if keys}


def replanning_hint(team):
    """根据本轮可执行选项重算缺口，不复述旧版本的纠偏记录。"""
    stale = [row["id"] for row in team["tasks"] if row["reason"] == "dependency_changed"]
    if not stale and not team.get("pending_verifications"):
        return ""
    if offer := team.get("repair_option"):
        action = "下游旧结论已失效。若仍需原分工，优先原样提交 team.repair_option 让成员重新核实，再复核原文。"
    elif offer := team.get("continue_option"):
        action = "成员尚未独立核对原文。可提交 team.continue_option 补查，或重派给发送人之外的成员。"
    else:
        targets = stale or [item["task_id"] for item in team["pending_verifications"]]
        action = "没有可直接继续的选项。先检查上游状态、权限和额度，不能重跑已取消或失权的任务。"
    if offer:
        targets = [item["id"] for item in offer["tasks"]]
    hint = (f"team.version={team['version']}，未完成任务 {', '.join(targets)}。{action}"
            "父级读取不能代替成员查证，直接 finish 仍有缺口。")
    return hint + ("已无需该分工时可显式取消。" if stale else "")


def planner_view(board, *, limit=1):
    from app.services.agent_team.work import view

    pending = [dict(task_id=row["id"], **item) for row in board["tasks"]
               for item in row.get("pending_verifications", ())]
    public = project(board)["tasks"]
    return {"version": board["version"], **({"pending_verifications": pending} if pending else {}),
            **_continue_options(board, public, limit),
            **({"work": list(view(board["work"]))} if board.get("work") else {}),
            **({"exchanges": board["exchanges"]} if board.get("exchanges") else {}),
            "tasks": [
        {**{key: row[key] for key in ("id", "member", "depends_on", "status", "attempt", "reason")},
         **({"previous_reads": row["previous_reads"]} if row.get("previous_reads") else {}),
         "locators": [dict(kind=ref["kind"], retained=ref in board.get("verified_resources", ()))
                      if ref.get("resource") else ref for ref in row["locators"]],
         **{key: status[key] for key in ("pending_verify_count", "recheck_read_count") if key in status}}
        for row, status in zip(board["tasks"], public, strict=True)]}


def parent_refs(row):
    return [*row["locators"], *(ref for ref in row.get("previous_reads", ()) if ref not in row["locators"])]


def _archive_reads(row):
    # 历次查读仍由父级逐页核验，不能作为当前尝试对下游的交付。
    reads = [ref for ref in parent_refs(row) if ref["kind"] == "workspace_file_read"]
    if reads:
        row["previous_reads"] = reads
    row["locators"] = []
    row.pop("recheck_read_count", None)


def dependency_owners(row, rows):
    return {key: [rows[key]["member"], rows[key]["attempt"]] for key in row["depends_on"]}


def _dependency_order(rows):
    pending = dict(rows)
    while pending:
        resolved = rows.keys() - pending.keys()
        ready = [key for key, row in pending.items() if resolved.issuperset(row["depends_on"])]
        if not ready:
            raise ToolSchemaValidationError("依赖不存在或成环。")
        for key in ready:
            yield pending.pop(key)


def validate_dependencies(rows):
    """按拓扑顺序复查完整任务图。已完成任务不能仅凭上游再次完成而恢复有效。"""
    for row in _dependency_order(rows):
        if row["status"] in {"queued", "blocked"} and any(
                rows[parent]["status"] == "cancelled"
                or rows[parent]["reason"] in {"access_denied", "dependency_revoked"}
                for parent in row["depends_on"]):
            row.update(status="blocked", reason="dependency_revoked")
        if not row["depends_on"] or row["status"] not in {"completed", "running"}:
            continue
        if (row.get("dependency_owners") != dependency_owners(row, rows)
                or any(rows[parent]["status"] != "completed" for parent in row["depends_on"])):
            _archive_reads(row)
            row.update(status="failed", reason="dependency_changed")


def propose(board, decision, policy):
    """整批先校验版本、归属和有向无环依赖。失败时不修改原板。"""
    if decision.action != "team":
        if decision.tasks or decision.version is not None:
            raise ToolSchemaValidationError("仅 team 可以提交任务和版本。")
        return None
    if decision.version != board["version"] or not 0 < len(decision.tasks) <= policy.max_calls_per_plan:
        raise ToolSchemaValidationError("请使用当前 team.version 和本轮允许的任务数。")
    new = deepcopy(board)
    rows = {row["id"]: row for row in new["tasks"]}
    touched = set()
    for item in decision.tasks:
        row = rows.get(item.id)
        if item.id in touched or (item.op == "delegate") != (row is None):
            raise ToolSchemaValidationError("任务 ID 重复或目标任务不存在。")
        touched.add(item.id)
        if len(set(item.depends_on)) != len(item.depends_on):
            raise ToolSchemaValidationError("依赖 ID 不得重复。")
        if item.op in {"cancel", "status"}:
            if item.member or item.goal or item.depends_on or item.file_ids or item.resources:
                raise ToolSchemaValidationError("状态查询和中止只需要 op 与 id。")
            if item.op == "cancel" and row["status"] != "completed":
                row.update(status="cancelled", reason="cancelled")
            continue
        if row and row["status"] == "cancelled":
            raise ToolSchemaValidationError("已取消任务不可继续或重派。")
        member = item.member or (row and row["member"])
        if (not member or not item.goal.strip() or (row and item.depends_on)
                or (row and (member == row["member"]) != (item.op == "continue"))):
            raise ToolSchemaValidationError("请提供独立 goal 和成员名，继续时保持原归属，重派时换成员；依赖只能创建时设置。")
        if member not in new["members"]:
            new["members"].append(member)
        if row is None:
            row = rows[item.id] = dict(id=item.id, attempt=0, depends_on=item.depends_on, file_ids=[],
                                        locators=[], goal=item.goal)
            new["tasks"].append(row)
        if item.resources and item.op != "delegate":
            raise ToolSchemaValidationError("仅首次委派可选择成员资源。")
        if item.resources:
            row["resources"] = item.resources
        if item.file_ids:
            if row["file_ids"] and not set(item.file_ids) <= set(row["file_ids"]):
                raise ToolSchemaValidationError("后续指引不能扩大文件范围。")
            row["file_ids"] = item.file_ids
        # 父级待核验区间与成员本轮可见范围独立。换人仅保留旧目标的权限约束。
        if row.get("guidance"):
            row.setdefault("scope_goals", []).append(row["guidance"])
        if item.op == "reassign":
            row.setdefault("scope_goals", []).append(row["goal"])
            row["goal"] = item.goal
        _archive_reads(row)
        row.pop("dependency_owners", None)
        row.update(member=member, guidance=item.goal if item.op == "continue" else "", attempt=row["attempt"] + 1,
                   status="queued", reason="")
    if max(len(rows), len(new["members"])) > policy.max_total_tool_calls:
        raise ToolSchemaValidationError("任务或成员数量超出总工具预算。")
    validate_dependencies(rows)
    if new != board:
        new["version"] += 1
    return new


def _remove_cancelled_history(board):
    if not board.get("verify_history"):
        return
    cancelled = {row["id"] for row in board["tasks"] if row["status"] == "cancelled"}
    kept = [item for item in board.pop("verify_history")
            if item["sender"] not in cancelled and item["recipient"] not in cancelled]
    if kept:
        board["verify_history"] = kept


def cancel_task(run, version, task_id):
    """由调用方锁定父任务，提交后旧版取消请求失效。"""
    progress = json.loads(run.tool_progress_json or "{}")
    board = progress.get("team", {})
    row = next((item for item in board.get("tasks", []) if item["id"] == task_id), None)
    if not row or board["version"] != version or row["status"] not in {"running", "queued"}:
        raise ValueError("协作版本或任务状态已变化")
    row.update(status="cancelled", reason="cancelled")
    row.pop("pending_verify_count", None)
    board["version"] += 1
    _remove_cancelled_history(board)
    run.tool_progress_json = json.dumps(progress)
    return public_board(run)


def close_board(run, status):
    progress = json.loads(run.tool_progress_json or "{}")
    board = progress.get("team", {})
    changed = False
    for row in board.get("tasks", []):
        if row["status"] in {"queued", "running"}:
            changed = True
            if status == "cancelled":
                row.update(status="cancelled", reason="cancelled")
                row.pop("pending_verify_count", None)
            else:
                row.update(status="failed", reason="interrupted")
    if changed:
        board["version"] += 1
        _remove_cancelled_history(board)
        run.tool_progress_json = json.dumps(progress)
        return public_board(run)


def _covers(pages, ref):
    """按半开区间核对同一版本，允许父任务使用不同分页大小。"""
    cursor = ref.get("line_start"), ref.get("start_char")
    target = ref.get("next_line"), ref.get("next_char")
    if not all(type(value) is int for value in cursor):
        return False
    if target != (None, None) and (not all(type(value) is int for value in target) or target <= cursor):
        return False
    for start, end in pages:
        if start > cursor:
            return False
        if end == (None, None) or target != (None, None) and end >= target:
            return True
        cursor = max(cursor, end)
    return False


def add_locator_page(pages, ref):
    from bisect import insort

    start = ref["line_start"], ref["start_char"]
    end = ref.get("next_line"), ref.get("next_char")
    group = pages.setdefault((ref["file_id"], ref["revision_id"]), [])
    insort(group, (start, end), key=lambda pair: pair[0])


def locator_pages(refs):
    pages = {}
    for ref in refs:
        add_locator_page(pages, ref)
    return pages


def read_pages(sources):
    from app.services.evidence_validation import workspace_page_range
    pages = {}
    for source in sources:
        if page := workspace_page_range(source):
            identity, start, end = page
            pages.setdefault(identity, []).append((start, end))
    for group in pages.values():
        group.sort(key=lambda pair: pair[0])
    return pages


def covered(pages, ref):
    return _covers(pages.get((ref["file_id"], ref.get("revision_id")), ()), ref)


def missing_checks(board, sources):
    """成员读过的区间须由父级核对，只有检索线索时至少核对一项。"""
    pages = read_pages(sources)
    read = {file_id for file_id, _ in pages}
    gaps = []
    for index, row in enumerate(board["tasks"], 1):
        resources = [ref for ref in row["locators"] if ref.get("resource")]
        if row.get("status") != "cancelled" and any(ref not in board.get("verified_resources", ()) for ref in resources):
            gaps.append(f"T{index}")
            continue
        # 旧读页仍须覆盖，但不能替代本次只有检索线索时的独立核对。
        refs = [ref for ref in row["locators"] if not ref.get("resource")]
        checked = [ref for ref in refs if ref["kind"] == "workspace_file_read"]
        if any(not covered(pages, ref) for ref in [*checked, *row.get("previous_reads", ())]):
            gaps.append(f"T{index}")
        elif not checked and refs and not any(
                (ref["file_id"], ref["revision_id"]) in pages if ref.get("revision_id")
                else ref["file_id"] in read for ref in refs):
            gaps.append(f"T{index}")
    return gaps
