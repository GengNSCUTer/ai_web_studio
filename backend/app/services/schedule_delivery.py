"""按真实进入本轮提示的资料核验交付，独立保存草稿和文件审批回执。"""

import base64
import json
import secrets
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select

from app.models.agent_runtime import AgentApproval, FileRevision
from app.models.project_file import ProjectFile
from app.services.agent_artifact_store import AgentArtifactStore
from app.services.agent_runtime_service import AgentRuntimeError, AgentRuntimeService
from app.services.artifact_delivery_service import ArtifactDeliveryError
from app.services.artifact_edit import may_replace, prepare_replace
from app.services.artifact_rendering import render_text_artifact
from app.services.citation_audit_service import citation_labels
from app.services.evidence_validation import complete_workspace_pages, usable_evidence
from app.services.schedule_resources import matches_original
from app.services.research_scope import current_scope, schedule_scope, DOCUMENT, SEARCH, safe_link
from app.services.schedule_service import check_scope, get
from app.services.tool_invocation_runtime import ToolInvocationRuntime
from app.services.tools.catalog import ToolCatalog
from app.services.tools.completion_verifier import sources_from_final_map
from app.services.tools.credentials import ToolCredentialResolver
from app.services.tools.schemas import tool_execution_snapshot
from app.services.workspace_authorization import consume_grant
from app.services.tools.file_edit_intent import write_forbidden


def collect_evidence(scope, target, baseline, external, public):
    """保留实际覆盖范围和工具版本。原始调用、参数和凭据不进入产物。"""
    citations = {item['citation_label']: item for item in public}
    sources = sources_from_final_map(citations)
    pages = complete_workspace_pages(sources)
    tools, files, links, references, gaps = {}, {}, [], {}, []
    for source in sources:
        label = source.citation_label
        meta = source.metadata
        key, fid = meta.get('tool_key'), meta.get('file_id')
        url = citations[label].get('url')
        original = next((s for s in external.sources if s.citation_label == label and s.metadata.get('tool_key') == key), None)
        access = original and original._checkpoint_access
        if (not access or access['run_id'] != scope.run_id or access['call'].tool_key != key):
            continue
        if id(source) in pages and fid in scope.documents:
            files[fid] = meta['revision_id']
            references[label] = f"{meta.get('file_name') or fid}（修订 {meta['revision_id']}）"
        elif (key == DOCUMENT and source.provider == 'public_document' and usable_evidence(source, complete=True)
              and meta.get('coverage_complete') and meta.get('page_body_chars') == len(source.display_text.strip())
              and safe_link(url) and access['call'].arguments.get('url') == url):
            if url not in scope.urls:
                proof = access.get('link_sources', {}).get(url)
                if not proof or proof['run_id'] != scope.run_id or proof['call'].tool_key not in SEARCH:
                    continue
                tools[proof['call'].tool_key] = proof['snapshot']
            links.append(url)
            references[label] = url
        else:
            continue
        tools[key] = access['snapshot']
    missing = set(scope.documents) - files.keys()
    if missing:
        gaps.append(f'所选文件未完整读取或正文被截断（{len(missing)} 项）。')
    if scope.query and not links:
        gaps.append('缺少完整的公开文档，搜索摘要和网页摘录不能作为全文。')
    if set(scope.urls) - set(links):
        gaps.append('指定的公开链接未全部核实。')
    if not references and not gaps:
        gaps.append('未取得带引用的完整资料。')
    if target and not baseline:
        gaps.append('报告原件不可下载或与解析正文不符。')
    return dict(target_id=target, baseline=baseline, files=files, links=links, tools=tools, references=references,
                gaps=gaps, query=scope.query, urls=list(scope.urls), delivery=scope.delivery)


def require_read_tools(db, task, tools, *, historical=False):
    """历史核对现有来源权限，本轮还要复查取证时的执行快照。"""
    resolver = ToolCredentialResolver(db)
    catalog = ToolCatalog(db=db, user_id=task.user_id, project_id=task.project_id)
    for key, snapshot in tools.items():
        tool = catalog.get_or_none(key)
        if (not tool or not tool.enabled_by_default or (not historical and snapshot != tool_execution_snapshot(tool))
                or not resolver.is_tool_enabled_for_workspace(project_id=task.project_id, tool_key=key)
                or not ToolInvocationRuntime.credential_allowed(resolver, task.user_id, tool)):
            raise ArtifactDeliveryError('读取工具或授权已变化。')


def recheck_evidence(db, run, evidence, *, lock=True):
    try:
        plan = get(db, run.user_id, run.schedule_id)
        check_scope(db, plan)
    except HTTPException:
        from app.services.schedule_research import scope_issue
        raise ArtifactDeliveryError(scope_issue(db, run)) from None
    if (plan.project_id != run.project_id or plan.conversation_id != run.conversation_id
            or current_scope(db, run.user_id, run.project_id, run.assistant_message_id) != schedule_scope(plan, run.id)
            or plan.delivery != evidence['delivery'] or plan.report_file_id != evidence['target_id']
            or plan.public_query != evidence['query'] or plan.urls != evidence['urls']
            or set(plan.file_ids) != evidence['files'].keys()):
        raise ArtifactDeliveryError('计划与本次触发的范围不一致。')
    if plan.report_file_id and write_forbidden(plan.goal):
        raise ArtifactDeliveryError('按计划要求只保留草稿，不写入工作区。')
    require_read_tools(db, plan, evidence['tools'])
    versions = dict(evidence['files'])
    if plan.report_file_id:
        if not may_replace(db, run.project_id):
            raise ArtifactDeliveryError('工作区不允许写回。')
        versions[plan.report_file_id] = evidence['baseline']
    for fid, expected in sorted(versions.items()):
        query = select(ProjectFile).filter_by(id=fid, user_id=run.user_id, project_id=run.project_id)
        item = db.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))
        latest = db.scalar(select(FileRevision).filter_by(project_file_id=fid)
                           .order_by(FileRevision.revision_number.desc()).limit(1)) if item else None
        if (not latest or latest.id != expected or item.parsed_text != latest.parsed_text
                or not matches_original(db, plan, item, item.parsed_text or '')):
            raise ArtifactDeliveryError('来源或报告原件的字节、版本无法核验。')
    return plan


def require_schedule_delivery(db, run, payload, target_id, *, lock=True):
    evidence = payload.get('schedule')
    if (not evidence or evidence.get('gaps') or evidence.get('target_id') != target_id
            or evidence.get('delivery') != 'report' or not evidence.get('references')):
        raise ArtifactDeliveryError('计划交付不完整或不允许替换该文件。')
    recheck_evidence(db, run, evidence, lock=lock)


def _store(db, run, evidence):
    references = [f'{key} {value}' for key, value in evidence['references'].items()]
    prefix = ('> 未完整交付。' + ' '.join(evidence['gaps']) + '\n\n') if evidence['gaps'] else ''
    name, _, data = render_text_artifact(file_name='计划报告.md', file_format='markdown',
        text=prefix + run.content, references=references)
    payload = dict(format='markdown', file_name=name, text=data.decode(), schedule=evidence,
                   data_base64=base64.b64encode(data).decode())
    return AgentArtifactStore(db).create(run=run, step=SimpleNamespace(id=run.id, chat_run_id=run.id),
        content_json=json.dumps(payload, ensure_ascii=False), artifact_type='rendered_file', max_bytes=5*1024*1024)


def _propose(db, plan, run, artifact, baseline):
    proposal = prepare_replace(db, run.user_id, artifact.id, plan.report_file_id, baseline, commit=False)
    grant_id = consume_grant(db, plan, run)
    if not grant_id:
        return '等待确认写回'
    service = AgentRuntimeService(db)
    approval = db.get(AgentApproval, proposal.approval_id)
    if approval.status != 'pending' or approval.target_id != artifact.id:
        raise ArtifactDeliveryError('审批状态已变化。')
    token = secrets.token_urlsafe(32)
    approval.decision_mode = 'schedule_grant'
    approval.nonce_hash = service._hash_text(token)
    db.flush()
    service.apply_approved_file_edit(approval_id=approval.id, user_id=run.user_id, approval_token=token, commit=False)
    approval.result_json = json.dumps({**json.loads(approval.result_json), 'grant_id': grant_id})
    db.flush()
    from app.services.artifact_receipts import deliveries
    if not any(d['status'] == 'verified' for item in deliveries(db, run.user_id, run_id=run.id)
               if item['artifact_id'] == artifact.id for d in item['deliveries']):
        raise ArtifactDeliveryError('写回后修订或原件回读失败。')
    return '报告已核验写回'


def finish_report(db, run, evidence):
    gaps = evidence['gaps']
    cited = set(citation_labels(run.content))
    if evidence['references'].keys() - cited:
        gaps.append('正文没有逐一引用完整来源。')
    if cited - evidence['references'].keys():
        gaps.append('正文含有无法核验全文的引用。')
    if not gaps:
        try:
            with db.begin_nested():
                plan = recheck_evidence(db, run, evidence)
                artifact = _store(db, run, evidence)
                stage = (_propose(db, plan, run, artifact, evidence['baseline']) if plan.report_file_id
                         else '已生成可下载附件')
                return artifact.id, stage
        except ArtifactDeliveryError as exc:
            gaps.append(str(exc))
        except (AgentRuntimeError, OSError, ValueError):
            gaps.append('报告审批或原件核验失败，未写入。')
    return _store(db, run, evidence).id, '仅生成部分草稿'
