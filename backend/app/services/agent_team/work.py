"""移植 DeepSeek Harness 任务板的创建、就绪判定和版本化归属转换，来源见 third_party/README.md。"""

from app.services.agent_team.access import Denied, verify_locators
from app.services.agent_team.board import covered, read_pages
from app.services.evidence_validation import usable_evidence, workspace_page_range
from app.services.tools.validation import ToolSchemaValidationError


CREATE = (
    "如需发布共享查证待办，从 member.create_options 选择相关的 decision 原样输出，"
    "ref 是本次搜索命中或已读区间的观察编号，可另加 blocked_by 指定已有查证编号数组。"
    "发起方应在自己阅读正文前先 create，占一次工具额度。如果另有必读要求，发布后仍须亲自查读。"
)
INSTRUCTIONS = (
    "共享查证接单时先输出 member.claim_option，或按 member.work 中其他 claimable 项的 id 和 revision 认领。"
    "认领后用 call 读取 locator 指定版本的正文，搜索命中须从头读完，原文定位须覆盖整个区间。"
    "读完后直接输出 member.complete_option 登记完成。只有 complete 能标记完成，finish 会放回所有未提交项。"
    "无法继续可按当前 work_id 和 revision 用 release 交回。每个动作占一次工具额度。"
    "member.work_result 是你上次已成功提交的查证动作，勿重复。create 后无需等待或自己认领，"
    "claim 后直接读正文，complete 后无需重提。已完成分工就 finish，不轮询。"
)


def lock_run(db, persistence):
    # SQLite 忽略 FOR UPDATE，须在读回执前取得写锁，防止独立连接同时覆盖同一版本。
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    return persistence._lock(db)


def _release(item):
    item.pop("owner")
    item.update(status="pending", revision=item["revision"] + 1)


def reconcile(work, tasks):
    """按创建顺序清理撤销和失主。依赖只能指向更早创建的任务。"""
    active = {t["id"]: t for t in tasks if t["status"] != "cancelled" and t.get("reason") != "access_denied"}
    cancelled, completed = set(), set()
    changed = False
    for item in work:
        if item["status"] == "cancelled":
            cancelled.add(item["id"])
        elif item["creator"]["id"] not in active or cancelled.intersection(item["blocked_by"]):
            cancelled.add(item["id"])
            changed = True
            item.update(status="cancelled", revision=item["revision"] + 1)
            item.pop("locator")
            item.pop("owner", None)
        elif item.get("owner"):
            owner = item["owner"]
            row = active.get(owner["id"])
            # 已完成项不因正常换人失效。撤销或失权时，连同依赖该次核验的下游项一起退回。
            if (not row or not completed.issuperset(item["blocked_by"]) or item["status"] == "in_progress"
                    and (row["status"] != "running" or any(row[k] != v for k, v in owner.items()))):
                changed = True
                _release(item)
            elif item["status"] == "completed":
                completed.add(item["id"])
    return changed


def _ready(item, completed):
    return item["status"] == "pending" and not item.get("owner") and completed.issuperset(item["blocked_by"])


def view(work):
    completed = {item["id"] for item in work if item["status"] == "completed"}
    for item in work:
        if item["status"] != "cancelled":
            ready = _ready(item, completed)
            yield dict(item, ready=ready)


def _covered(pages, locator):
    if locator["kind"] == "workspace_file_search":
        locator = dict(locator, line_start=1, start_char=0)
    return covered(pages, locator)


def prepare(member, work, sources):
    own = member.peers[member.task_id]
    pages = read_pages(sources)
    visible = {item["id"]: item["locator"] for item in work
               if item["status"] != "cancelled" and own.scope.permits(item["locator"])}
    previous = {row["id"] for row in member.hints.get("work", ()) if row["claimable"]}
    items = []
    for row in view(work):
        if row["id"] not in visible:
            continue
        ref = visible[row["id"]]
        row["blocked_by"] = [key for key in row["blocked_by"] if key in visible]
        checked = _covered(pages, ref)
        items.append(dict(row, mine=row.get("owner") == own.address, covered=checked,
                          claimable=row["ready"] and not checked and row["creator"]["member"] != own.address["member"]))
    member.hints["work"] = items
    claim = next((row for row in items if row["claimable"]), None)
    if claim and not any(row["mine"] and row["status"] == "in_progress" for row in items):
        member.hints["claim_option"] = dict(action="claim", work_id=claim["id"], revision=claim["revision"])
    else:
        member.hints.pop("claim_option", None)
    ready = next((row for row in items if row["mine"] and row["covered"] and row["status"] == "in_progress"), None)
    if ready:
        member.hints["complete_option"] = dict(action="complete", work_id=ready["id"], revision=ready["revision"])
    else:
        member.hints.pop("complete_option", None)
        member.hints.pop("work_reminder", None)
    if member.hints.get("work_result", {}).get("work_id") not in visible:
        member.hints.pop("work_result", None)
    return any(row["claimable"] and row["id"] not in previous for row in items)


def verify(member, work, db, run, catalog):
    refs = {item["id"]: item["locator"] for item in work if item["status"] != "cancelled"}
    shown = member.hints["work"]
    if any(refs.get(item["id"]) != item["locator"] for item in shown):
        raise Denied()
    verify_locators(db, run, catalog, [item["locator"] for item in shown], member.peers[member.task_id].scope)


def _locator(source):
    if source and workspace_page_range(source):
        fields = ("file_id", "revision_id", "line_start", "line_end", "start_char", "next_line", "next_char")
    elif (source and source.provider == "workspace" and source.source_type == "workspace_file_search"
          and source.metadata.get("tool_key") == "workspace.files.search" and usable_evidence(source)
          and not source.metadata.get("agent_evidence_stale") and source.metadata.get("file_id")
          and source.metadata.get("revision_id")):
        fields = ("file_id", "revision_id")
    else:
        return None
    return dict(kind=source.source_type, **{k: source.metadata[k] for k in fields if source.metadata.get(k) is not None})


def progress_count(sources, added, scope):
    """保留查询页和游标，只按已授权的文件修订和实际读页计算成员进展。"""
    fresh = {id(source) for source in added}
    seen = set()
    pages = set()
    count = 0
    # 合并器也会原位替换过期来源，先处理旧证据，不能假定新增结果总在末尾。
    for source in sorted(sources, key=lambda item: id(item) in fresh):
        meta = source.metadata
        if source.provider != "workspace" or meta.get("agent_evidence_stale") or not usable_evidence(source):
            continue
        if source.source_type == "workspace_file_list" and meta.get("tool_key") == "workspace.files.list":
            entries = meta.get("raw", {}).get("files", ())
        elif _locator(source):
            entries = [meta]
        else:
            continue
        files = {(item["file_id"], item["revision_id"]) for item in entries
                 if item.get("file_id") and item.get("revision_id") and scope.permits(item)}
        if not files:
            continue
        page = workspace_page_range(source)
        if id(source) in fresh and (files - seen or page and page not in pages):
            count += 1
        seen.update(files)
        if page:
            pages.add(page)
    return count


def candidate(sources, ref):
    locator = _locator(sources[ref - 1]) if 0 < ref <= len(sources) else None
    if not locator:
        raise ToolSchemaValidationError("仅可提交本次搜索命中或实际查读的正文 ref。")
    return locator


def create_options(member, sources, limit):
    """沿用实际观察序号，只提示种类和动作，不复制定位或原文。"""
    scope = member.peers[member.task_id].scope
    known = [item["locator"] for item in member.hints["work"]]
    options = []
    for ref, source in enumerate(sources, 1):
        if len(options) >= limit:
            break
        locator = _locator(source)
        if not locator or not scope.permits(source.metadata) or locator in known:
            continue
        if any(row["file_id"] == locator["file_id"] and row["revision_id"] == locator["revision_id"]
               and row["kind"] == "workspace_file_search" for row in known):
            continue
        options.append(dict(kind=locator["kind"], decision=dict(action="create", ref=ref)))
        known.append(locator)
    return options


def needs_read(hints):
    # 排序早于本轮授权刷新。刚领单时，上一轮展示的 work 仍是待认领。
    return hints.get("work_result", {}).get("action") == "claim" or any(
        row["mine"] and not row["covered"] and row["status"] == "in_progress" for row in hints.get("work", ()))


def read_option(hints, candidates, sources):
    """仅按重新授权后的可见定位和本轮展开的工具定义，建议同一修订的首个未读区间。"""
    if not any(tool["tool_key"] == "workspace.files.read" and tool["read_only"] for tool in candidates):
        return None
    for row in hints["work"]:
        if not row["mine"] or row["covered"] or row["status"] != "in_progress":
            continue
        ref = row["locator"]
        cursor = ref.get("line_start", 1), ref.get("start_char", 0)
        for start, end in read_pages(sources).get((ref["file_id"], ref["revision_id"]), ()):
            if start > cursor:
                break
            if end == (None, None):
                return None
            cursor = max(cursor, end)
        args = dict(file_id=ref["file_id"], expected_revision_id=ref["revision_id"])
        if cursor != (1, 0):
            args.update(start_line=cursor[0], start_char=cursor[1])
        return dict(action="call", calls=[dict(tool_key="workspace.files.read", arguments=args)])
    return None


def planning_hint(hints, spec):
    """交接与正文核验是两个动作，避免普通文件提示要求成员提前结束或跳过交接。"""
    items = hints.get("work", ())
    if hints.get("complete_option"):
        return "已读完认领范围，先提交 member.complete_option，直接 finish 会放回未提交项。"
    if hints.get("read_option"):
        return "已认领。可直接输出 member.read_option 查读当前缺失的原文，再按覆盖情况续读或提交 complete，无法继续则 release。"
    if any(row["mine"] and row["status"] == "in_progress" for row in items):
        return "已认领。按定位亲自查读完整范围后提交 complete，无法继续则 release。"
    if hints.get("claim_option"):
        return "若你负责接单，先用 member.claim_option 认领，再查读并登记完成。"
    published = any(row["creator"] == hints.get("address") for row in items)
    if not published and not hints.get("create_options"):
        return ""
    hint = "独立查读和明确要求的正文仍须自己读取。"
    if published:
        hint += "已发布项勿重复提交。"
        if not spec:
            hint += "若仅负责寻源交接，已发布的搜索命中可直接 finish，候选声明仍显示未核验，由接单人独立查读。"
    if hints.get("create_options"):
        hint += "若负责发布待办，请现在直接输出对应的 member.create_options 中的 decision，先交接再处理其他要求。"
    return hint


def next_options(hints, execution, candidates, sources):
    """成员空转时只建议本次已披露的选项，选择与实际执行仍走原规划和授权。"""
    items = hints["work"]
    options = dict(published=sum(row["creator"] == hints["address"] for row in items),
                   finish={"action": "finish"})
    if hints.get("complete_option"):
        return dict(options, complete=hints["complete_option"])
    if hints.get("claim_option"):
        return dict(options, claim=hints["claim_option"])
    mine = next((row for row in items if row["mine"] and row["status"] == "in_progress"), None)
    if mine:
        if hints.get("read_option"):
            options["read"] = hints["read_option"]
        return dict(options, release=dict(action="release", work_id=mine["id"], revision=mine["revision"]))
    if hints.get("create_options"):
        choice = hints["create_options"][0]
        options["publish"] = choice["decision"]
        ref = choice["decision"]["ref"]
        locator = candidate(sources, ref)
        file_id = locator["file_id"]
        if (choice["kind"] == "workspace_file_search"
                and any(t["tool_key"] == "workspace.files.read" for t in candidates)
                and (file_id, locator["revision_id"]) not in read_pages(sources)
                and any(row.get("ref") == ref and row.get("metadata", {}).get("file_id") == file_id
                        for row in execution.get("observations", ()))):
            read = dict(tool_key="workspace.files.read", arguments=dict(file_id=file_id))
            options["read"] = dict(action="call", calls=[read])
    return options


def handed_off(member, requirements, report, sources):
    """只允许本次已发布的搜索命中解除同一候选的调度阻断，不修改任何证据状态。"""
    hints = member.hints
    if (hints.get("rechecks") or any(row["purpose"] == "verify" and not row["covered"]
            for row in [*hints.get("inbox", ()), *hints.get("received", ())])
            or any(row["mine"] and row["status"] == "in_progress" for row in hints.get("work", ()))):
        return False
    own = member.peers[member.task_id]
    # finish 入锁时已从密封回执重新生成可见任务，并校验权限和修订号。
    published = [row["locator"] for row in hints.get("work", ()) if row["creator"] == own.address
                 and (row["ready"] or row["status"] in {"in_progress", "completed"})
                 and row["locator"]["kind"] == "workspace_file_search"]
    if not published:
        return False
    hits = {ref["file_id"] for source in sources if (ref := _locator(source)) and ref in published}
    allowed = {target for target, key in own.scope.candidates if key in hits and own.scope.ids.admits(key)}
    gaps = [req for req, result in zip(requirements, report, strict=True) if result["status"] == "unverified"]
    return bool(gaps) and all(req["kind"] == "resource" and req.get("workspace_target")
                              and req["target"] in allowed for req in gaps)


def apply(member, work, decision, sources, db, run, catalog):
    """调用方持有父运行锁。仅采信本轮展示过且仍然有效的任务编号。"""
    own = member.peers[member.task_id]
    shown = {row["id"]: row for row in member.hints["work"]}
    action = decision.action

    def reject(code):
        member.hints["work_error"] = code
        if code == "duplicate":
            raise ToolSchemaValidationError("该定位已创建查证，不能再次 create。若分工已完成请 finish，否则处理其他项。")
        raise ToolSchemaValidationError("查证任务未更新，请检查 member.work_error 和最新 member.work。")

    def result(item):
        receipt = dict(action=action, actor=own.address, work_id=item["id"], revision=item["revision"],
                       status=item["status"], success=True)
        if action == "create":
            receipt["ref"] = decision.ref
        return receipt

    if action == "create":
        ref = candidate(sources, decision.ref)
        verify_locators(db, run, catalog, [ref], own.scope)
        if any(item.get("locator") == ref for item in work):
            reject("duplicate")
        deps = decision.blocked_by
        if len(set(deps)) != len(deps) or not shown.keys() >= set(deps):
            reject("invalid_dependency")
        work.append(dict(id=f"W{len(work) + 1}", revision=1, status="pending", creator=own.address,
                         blocked_by=deps, locator=ref))
        return result(work[-1])
    row = shown.get(decision.work_id)
    if not row:
        reject("unavailable")
    item = next(item for item in work if item["id"] == row["id"])
    if decision.revision != item["revision"] or row["revision"] != item["revision"]:
        reject("stale_revision")
    if action == "claim":
        completed = {entry["id"] for entry in work if entry["status"] == "completed"}
        if (not row["claimable"] or not _ready(item, completed) or own.address["member"] == item["creator"]["member"]
                or _covered(read_pages(sources), item["locator"])):
            reject("not_claimable")
        item.update(status="in_progress", owner=own.address)
    elif item["status"] != "in_progress" or item["owner"] != own.address:
        reject("not_owner")
    elif action == "release":
        _release(item)
        return result(item)
    elif action == "complete":
        if not _covered(read_pages(sources), item["locator"]):
            reject("missing_read")
        item.update(status="completed")
    else:
        reject("invalid_action")
    item["revision"] += 1
    return result(item)


def review_counts(run_id, progress, tasks, limit, *, public=False):
    """只从同一运行的本轮回执投影计数，不向终审核验模型披露查证对象。"""
    from app.services.agent_team.board import unseal
    from app.services.chat_tool_runtime import ChatToolStateUnavailable

    if "team_receipt" not in progress:
        return {}
    saved = unseal(run_id, progress["team_receipt"])
    pool = saved.get("work", [])
    if not pool:
        return {}
    if type(saved.get("round")) is not int or saved["round"] != progress.get("team_round") or len(pool) > limit:
        raise ChatToolStateUnavailable("共享查证回执无效")
    reconcile(pool, tasks)
    current = {row["id"]: row for row in tasks}
    counts = dict(completed=0, pending=0)
    claimed = 0
    for item in pool:
        if item["status"] == "cancelled":
            continue
        for address in (item["creator"], item.get("owner")):
            if address:
                row = current.get(address["id"])
                if (not row or not 0 < address["attempt"] <= row["attempt"]
                        or address["attempt"] == row["attempt"] and address["member"] != row["member"]):
                    raise ChatToolStateUnavailable("共享查证归属无效")
        if item["status"] in {"completed", "in_progress"}:
            if not item.get("owner") or item["creator"]["member"] == item["owner"]["member"]:
                raise ChatToolStateUnavailable("共享查证缺少独立查读")
        if item["status"] == "completed":
            counts["completed"] += 1
        elif item["status"] in {"pending", "in_progress"}:
            counts["pending"] += 1
            claimed += int(item["status"] == "in_progress")
        else:
            raise ChatToolStateUnavailable("共享查证状态无效")
    if public:
        return dict(completed=counts["completed"], in_progress=claimed)
    return counts if any(counts.values()) else {}
