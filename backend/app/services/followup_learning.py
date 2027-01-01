"""从本人明确选择的纠正中提炼私有说明，绝不把反馈正文当作可执行指令。"""

import json
import re
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Bundle

from app.core.config import settings
from app.models.chat_run import ChatRun
from app.models.personal import FollowupCheck, FollowupState, PersonalTask
from app.models.plugin import PluginInstallation, PluginPublication, PluginRelease
from app.schemas.plugins import PluginManifestCreate, PluginReviewUpdate
from app.schemas.schedule import MethodSelection
from app.services import followup_service, schedule_service
from app.services.followup_context import readable_sources
from app.services.followup_patterns import recommend
from app.services.personal_tasks import lock_owner, now
from app.services.personal_threads import safe_summary
from app.services.plugin_market import PluginMarketError
from app.services.plugin_service import PluginError, PluginService
from app.services.research_scope import forbids_network
from app.services.skill_catalog import SkillCatalogError

_UNAVAILABLE = "所选方法或来源已失效，请停用方法或恢复授权。"
_FIELDS = {"scope": "适用范围", "steps": "步骤", "exception": "例外"}


def propose_method(criteria: list[str]) -> dict:
    """只有所有纠正都明确支持时才提出专项规则。含否定、例外或不明确的组合退回通用选项。"""
    scope = {"current": "按当前计划的明确条件筛选变化。", "review": "仅在重新评估上次判断时参考本方法。"}
    steps = {"evidence": "先找本轮原文，再逐项核对适用条件。", "compare": "先列出原判断的限制，再用本轮原文检查哪些限制已经改变。"}
    exception = {"uncertain": "证据有冲突时先列待查问题。", "repeat": "只有出处变动时不重复提醒。"}
    for key, rule, text in (
        ("stable", r"(?:稳定版|正式版)", "只考虑稳定版或正式版的变化。"),
        ("offline", r"(?:离线|断网)", "只考虑明确支持离线使用的变化。"),
    ):
        if len(criteria) >= 2 and all(
            re.search(r"(?:^|[。；，,])(?:请)?(?:只|仅)(?:看|关注|接受|限|跟进|提醒)?" + rule, item)
            and not re.search(r"非|不|无须|除|例外|以外|之外|或|也|但|测试版|预览版|允许|[？?]", item)
            for item in criteria
        ):
            scope = {key: text, **scope}
    basis = (f"本人选取了 {len(criteria)} 次纠正，仅采用以上选定的范围、步骤和例外。"
             if len(scope) > 2 else "未识别出一致的专项要求，仅提供通用核对步骤。")
    # 自定义始终由用户主动选择，不复制任何纠正原文或改写已发行方法的依据。
    scope["custom"] = "自定义共同条件"
    choices = dict(scope=scope, steps=steps, exception=exception)
    return dict(options={k: [dict(key=id_, text=text) for id_, text in items.items()] for k, items in choices.items()},
                selection={k: next(iter(items)) for k, items in choices.items()}, basis=basis)


def _instructions(preview, selection):
    lines = []
    for key, title in _FIELDS.items():
        choices = {item["key"]: item["text"] for item in preview["options"][key]}
        if selection.get(key) not in choices:
            raise HTTPException(422, "请从本次候选中选择适用范围、步骤和例外")
        lines.append(title + "：" + choices[selection[key]])
    basis = ("本人选取纠正后自行概括共同条件，当前任务明确的例外优先。"
             if selection["scope"] == "custom" else preview["basis"])
    return "\n".join([*lines, "依据：" + basis])


def _correction_rows(db, uid, project_id, refs=None):
    columns = Bundle("check", FollowupCheck.run_id, FollowupCheck.version, FollowupCheck.feedback,
                     FollowupCheck.sources, FollowupCheck.method_release_id)
    query = (select(PersonalTask, columns)
             .join(FollowupCheck, FollowupCheck.task_id == PersonalTask.id)
             .join(ChatRun, ChatRun.id == FollowupCheck.run_id)
             .where(PersonalTask.user_id == uid, PersonalTask.project_id == project_id,
                    PersonalTask.scheduler == schedule_service.WORKSPACE, PersonalTask.delivery == "followup",
                    ChatRun.user_id == uid, ChatRun.project_id == project_id, ChatRun.source == "schedule",
                    ChatRun.schedule_id == PersonalTask.id, ChatRun.conversation_id == PersonalTask.conversation_id,
                    ChatRun.status == "succeeded", FollowupCheck.outcome.in_(("quiet", "notify", "prepare")),
                    func.json_array_length(FollowupCheck.feedback) > 0))
    requested = {(ref["run_id"], ref["version"]) for ref in refs} if refs is not None else None
    if requested is not None:
        query = query.where(FollowupCheck.run_id.in_({run_id for run_id, _ in requested}))
    groups = defaultdict(list)
    for task, check in db.execute(query.execution_options(populate_existing=True)):
        item = followup_service.latest_revision(check, uid)
        if item and not item.get("plan_only") and (requested is None or (check.run_id, item["version"]) in requested):
            groups[task].append((check, item))
    valid, methods = {}, {}
    for task, checks in groups.items():
        try:
            schedule_service.check_scope(db, task, for_history=True)
        except HTTPException:
            continue
        allowed = readable_sources(db, task, [check for check, _ in checks])
        for check, item in checks:
            if check.run_id not in allowed:
                continue
            if check.method_release_id:
                methods[check.run_id] = check.method_release_id
            valid[check.run_id, item["version"]] = dict(
                run_id=check.run_id, version=item["version"], task_id=task.id, task_title=safe_summary(task.title),
                criteria=safe_summary(item["criteria"]), created_at=item["created_at"])
    return valid, methods


def visible_methods(db, uid, project, ids):
    """逐层核对纠正所依赖的早期方法。仅遍历被引用的版本，循环或缺失的来源不可见。"""
    pending, checked, dependencies = set(ids), set(), {}
    while pending:
        checked.update(pending)
        releases = db.scalars(select(PluginRelease).where(
            PluginRelease.user_id == uid, PluginRelease.id.in_(pending)))
        by_pub = {json.loads(r.manifest_json).get("publication_id"): r for r in releases}
        pubs = db.scalars(select(PluginPublication).where(
            PluginPublication.user_id == uid, PluginPublication.followup_project_id == project,
            PluginPublication.id.in_(by_pub), PluginPublication.visibility == "private",
            PluginPublication.status == "private_ready")).all()
        refs = [ref for pub in pubs for ref in pub.followup_sources["sources"]]
        if not refs:
            break
        valid, methods = _correction_rows(db, uid, project, refs)
        for pub in pubs:
            release = by_pub[pub.id]
            if release.plugin_key != pub.plugin_key or release.version != pub.version:
                continue
            try:
                _verified(pub, release, valid)
            except HTTPException:
                continue
            dependencies[release.id] = {methods[r["run_id"]] for r in pub.followup_sources["sources"]
                                        if r["run_id"] in methods}
        pending = set(methods.values()) - checked
    return _visible_dependencies(dependencies)


def _visible_dependencies(dependencies):
    sorter = TopologicalSorter(dependencies)
    try:
        sorter.prepare()
    except CycleError:
        # 循环和依赖循环的节点无法就绪，仍可处理其他独立分支。
        pass
    visible = set()
    while ready := sorter.get_ready():
        # graphlib 会自动补入缺失的前置节点，不能将这些未通过核验的版本标记为完成。
        verified = [key for key in ready if key in dependencies]
        visible.update(verified)
        sorter.done(*verified)
    return visible


def _corrections(db, uid, project_id, refs=None):
    valid, methods = _correction_rows(db, uid, project_id, refs)
    visible = visible_methods(db, uid, project_id, set(methods.values()))
    return {key: row for key, row in valid.items() if key[0] not in methods or methods[key[0]] in visible}


def selected_criteria(corrections, refs):
    """本地预览与可选模型提炼均只使用本人选中的纠正，保持选择顺序。"""
    if not 2 <= len(refs) <= 8 or len({ref["run_id"] for ref in refs}) != len(refs):
        raise HTTPException(422, "请选取不同检查中的纠正")
    try:
        return [corrections[ref["run_id"], ref["version"]]["criteria"] for ref in refs]
    except KeyError:
        raise HTTPException(404, "找不到所选纠正或已无权使用") from None


def _candidate(corrections, refs):
    return propose_method(selected_criteria(corrections, refs))


def _publication(service, uid, release):
    manifest = json.loads(release.manifest_json)
    if (manifest.get("publication_id") and manifest.get("plugin_key") == release.plugin_key
            and manifest.get("version") == release.version and manifest.get("skills") == [release.plugin_key]
            and not manifest.get("scripts") and not manifest.get("tool_keys")):
        return service.publication(uid, manifest)
    return None


def _verified(pub, release, corrections):
    saved = pub.followup_sources
    try:
        selection = MethodSelection.model_validate(saved["selection"]).model_dump(exclude_none=True)
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, _UNAVAILABLE) from None
    # 原有 Skill 版本锁只覆盖固定说明。双向比对，防止同一发行的条件被替换或降级为普通选项。
    manifest = json.loads(release.manifest_json)
    revision = PluginService.revision(saved) if selection["scope"] == "custom" else None
    if (manifest.get("followup_revision") != revision or saved["selection"] != selection
            or manifest.get("publication_id") != pub.id):
        raise HTTPException(409, _UNAVAILABLE)
    preview = _candidate(corrections, saved["sources"])
    preview["selection"] = selection
    text = _instructions(preview, selection)
    payload = json.loads(pub.manifest_json)
    if (payload["kind"] != "skill" or payload.get("tool_keys") or payload.get("optional_tool_keys")
            or payload.get("bundle") or payload.get("instructions") != text):
        raise HTTPException(409, _UNAVAILABLE)
    return preview, text


def resolve_method(db, task, state):
    """只认计划保存的具体版本。失效时不改用最新版，也不悄悄丢弃已选方法。"""
    if not state.method_release_id:
        return None
    if not settings.personal_followup_learning or not task.project_id:
        raise HTTPException(409, _UNAVAILABLE)
    try:
        uid = task.user_id
        service = PluginService(db, followup_project=task.project_id)
        release = db.get(PluginRelease, state.method_release_id, populate_existing=True)
        pub = _publication(service, uid, release) if release and release.user_id == uid else None
        if not pub or pub.version != release.version:
            raise HTTPException(409, _UNAVAILABLE)
        preview, text = _verified(pub, release, _corrections(db, uid, task.project_id, pub.followup_sources["sources"]))
        context = service.skills.resolve_for_execution(db=db, user_id=uid, project_id=task.project_id,
            skill_key=pub.plugin_key, followup_release_id=release.id)
        if (context.version != release.version or context.allowed_tool_keys or context.required_tool_keys
                or context.optional_tool_keys or context.script_paths or context.requires_tool_execution
                or context.planner_instructions != (text,)):
            raise HTTPException(409, _UNAVAILABLE)
        if condition := preview["selection"].get("user_condition"):
            if task.public_query and forbids_network(condition):
                raise HTTPException(409, _UNAVAILABLE)
            # 只作为当前任务的用户数据，不进入系统提示、插件说明、工具或公开检索参数。
            return dict(instructions=text, user_condition=condition)
        return text
    except (PluginError, SkillCatalogError, PluginMarketError, HTTPException, KeyError, TypeError, ValueError):
        raise HTTPException(409, _UNAVAILABLE) from None


def _in_use(db, uid, project_id, release_id):
    return db.scalars(select(PersonalTask).join(FollowupState).where(
        PersonalTask.user_id == uid, PersonalTask.project_id == project_id, PersonalTask.delivery == "followup",
        PersonalTask.scheduler == schedule_service.WORKSPACE, FollowupState.method_release_id == release_id)
        .order_by(PersonalTask.id)).all()


def _installed(db, uid, project_id, release_id=None):
    keys = select(PluginPublication.plugin_key).where(
        PluginPublication.user_id == uid, PluginPublication.followup_project_id == project_id)
    query = (select(PluginRelease).join(PluginInstallation, PluginInstallation.release_id == PluginRelease.id)
             .where(PluginRelease.user_id == uid, PluginInstallation.user_id == uid,
                    PluginRelease.plugin_key == PluginInstallation.plugin_key, PluginRelease.plugin_key.in_(keys)))
    if release_id:
        query = query.where(PluginRelease.id == release_id)
    return db.scalars(query.order_by(PluginRelease.created_at.desc(), PluginRelease.id.desc())).all()


def _describe(db, task, state):
    result = dict(version=state.version, method_release_id=state.method_release_id, corrections=[], methods=[])
    if not settings.personal_followup_learning:
        return result
    uid, project = task.user_id, task.project_id
    service = PluginService(db, followup_project=project)
    corrections = _corrections(db, uid, project)
    result["corrections"] = sorted(corrections.values(), key=lambda item: item["created_at"], reverse=True)
    for release in _installed(db, uid, project):
        pub = _publication(service, uid, release)
        if not pub:
            continue
        used = _in_use(db, uid, project, release.id)
        try:
            preview, _ = _verified(pub, release, corrections)
            available = True
        except HTTPException:
            preview, available = propose_method([]), False
        previous = service.previous_release(uid, release) if available else None
        result["methods"].append(dict(
            release_id=release.id, version=release.version,
            title=json.loads(pub.manifest_json)["name"] if available else "来源不可用的方法",
            sources=pub.followup_sources["sources"] if available else [], available=available, **preview,
            in_use=[dict(task_id=t.id, title=safe_summary(t.title)) for t in used],
            rollback_version=previous.version if previous and _publication(service, uid, previous) else None))
    result["recommendation"] = recommend(db, task, state, result["corrections"], result["methods"])
    return result


def describe(db, uid, key, project_id):
    if not settings.personal_followup_learning:
        raise HTTPException(404, "个人方法未开启")
    task, state = followup_service._load(db, uid, key, project_id)
    return _describe(db, task, state)


def _publish(db, service, uid, project, refs, selection, pub=None, release=None):
    corrections = _corrections(db, uid, project, refs)
    preview = _candidate(corrections, refs)
    text = _instructions(preview, selection)
    query = select(PluginPublication).where(PluginPublication.user_id == uid,
                                           PluginPublication.followup_project_id == project)
    if pub is None:
        if any(row.followup_sources["sources"] == refs for row in db.scalars(query.where(
                PluginPublication.status == "private_ready"))):
            raise HTTPException(409, "所选纠正已保存为方法，请编辑原方法")
        slug, version = "method-" + uuid4().hex, "1"
    else:
        _verified(pub, release, corrections)
        if selection == pub.followup_sources["selection"]:
            raise HTTPException(409, "方法内容未变化")
        slug = pub.plugin_key.rsplit(".", 1)[1]
        version = str(1 + max(int(row.version) for row in db.scalars(query.where(
            PluginPublication.plugin_key == pub.plugin_key))))
    title = text.splitlines()[0].split("：", 1)[-1].rstrip("。")
    saved = dict(sources=refs, selection=selection)
    publication = service.market.submit(uid, PluginManifestCreate(
        slug=slug, version=version, name=title, description="仅在本人指定的同一工作区跟进中使用。",
        visibility="private", kind="skill", instructions=text, output_contract="只按当前跟进格式给出候选判断。"),
        followup_sources=saved)
    service.install(uid, publication["plugin_key"])
    installed, manifest = service.installed_release(uid, publication["plugin_key"])
    if not installed or manifest.get("publication_id") != publication["id"]:
        raise HTTPException(409, "发行版本已变化，请重新保存")
    if selection["scope"] == "custom":
        release = db.get(PluginRelease, installed.release_id)
        manifest["followup_revision"] = service.revision(saved)
        release.manifest_json = json.dumps(manifest, ensure_ascii=False)
        db.flush()


def _assign(db, task, release_id):
    schedule_service._invalidate_followup(db, task)
    state = db.get(FollowupState, task.id)
    state.method_release_id = release_id
    task.updated_at = now()
    db.flush()


def _change(db, uid, task, state, payload):
    action, project = payload.action, task.project_id
    if task.status != "active" and action not in ("disable", "revoke"):
        raise HTTPException(409, "请在运行中的跟进计划内管理方法")
    if action not in ("disable", "revoke"):
        schedule_service.check_scope(db, task)
    service = PluginService(db, followup_project=project)
    if action == "save":
        refs = sorted([ref.model_dump() for ref in payload.sources], key=lambda ref: ref["run_id"])
        _publish(db, service, uid, project, refs, payload.selection.model_dump(exclude_none=True))
        return
    releases = _installed(db, uid, project, payload.release_id)
    if action == "disable":
        if state.method_release_id != payload.release_id:
            raise HTTPException(409, "请刷新后核对已选版本")
        _assign(db, task, None)
        if releases and not _in_use(db, uid, project, payload.release_id):
            # 即使发行已失效也允许主动解除本计划的选择。
            if _publication(service, uid, releases[0]):
                service.enable(uid, releases[0].plugin_key, project, False)
        return
    if not releases:
        release = db.get(PluginRelease, payload.release_id)
        if release and release.user_id == uid and db.scalar(select(PluginPublication.id).where(
                PluginPublication.user_id == uid, PluginPublication.followup_project_id == project,
                PluginPublication.plugin_key == release.plugin_key).limit(1)):
            raise HTTPException(409, "所选版本已变化，请刷新")
        raise HTTPException(404, "未找到所选方法")
    release = releases[0]
    pub = _publication(service, uid, release)
    if not pub:
        raise HTTPException(409, _UNAVAILABLE)
    if action == "enable":
        if state.method_release_id:
            raise HTTPException(409, "请先停用已有方法")
        service.enable(uid, pub.plugin_key, project, True)
        _assign(db, task, release.id)
        resolve_method(db, task, state)
        return

    used = _in_use(db, uid, project, release.id)
    if sorted(payload.affected_task_ids) != [t.id for t in used]:
        raise HTTPException(409, "受影响的跟进计划已变化，请刷新后重新确认")
    for other in used:
        _assign(db, other, None)
    if action == "update":
        _publish(db, service, uid, project, pub.followup_sources["sources"],
                 payload.selection.model_dump(exclude_none=True), pub, release)
    elif action == "rollback":
        service.rollback(uid, pub.plugin_key)
        previous = db.get(PluginRelease, service.installation(uid, pub.plugin_key).release_id)
        old = _publication(service, uid, previous)
        if not old:
            raise HTTPException(409, _UNAVAILABLE)
        _verified(old, previous, _corrections(db, uid, project, old.followup_sources["sources"]))
    else:
        service.enable(uid, pub.plugin_key, project, False)
        versions = db.scalars(select(PluginPublication).where(PluginPublication.plugin_key == pub.plugin_key,
            PluginPublication.user_id == uid, PluginPublication.followup_project_id == project,
            PluginPublication.status == "private_ready")).all()
        for version in versions:
            service.market.review(uid, version.id, PluginReviewUpdate(decision="revoke", reason="本人撤回私有跟进方法"))


def manage(db, uid, key, project_id, payload):
    """一次提交完成方法变更和受影响计划的失效处理。预览只读取获准的当前反馈。"""
    if not settings.personal_followup_learning and payload.action != "disable":
        raise HTTPException(404, "个人方法未开启")
    try:
        if payload.action != "preview":
            lock_owner(db, uid)
            ids = {key, *(payload.affected_task_ids or [])}
            db.scalars(select(PersonalTask).where(PersonalTask.user_id == uid,
                PersonalTask.project_id == project_id, PersonalTask.id.in_(ids),
                PersonalTask.delivery == "followup").order_by(PersonalTask.id).with_for_update()).all()
        task, state = followup_service._load(db, uid, key, project_id, lock=payload.action != "preview")
        if payload.expected_version != state.version:
            raise HTTPException(409, "跟进状态已变化，请刷新后重试")
        if payload.action == "preview":
            if task.status != "active":
                raise HTTPException(409, "请在运行中的计划内提炼方法")
            schedule_service.check_scope(db, task)
            refs = [item.model_dump() for item in payload.sources]
            return _candidate(_corrections(db, uid, project_id, refs), refs)
        _change(db, uid, task, state, payload)
        result = _describe(db, task, state)
        db.commit()
        return result
    except (PluginError, PluginMarketError, SkillCatalogError, IntegrityError) as exc:
        db.rollback()
        raise HTTPException(409, _UNAVAILABLE) from exc
    except Exception:
        db.rollback()
        raise
