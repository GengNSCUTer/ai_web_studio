"""仅对本轮临时资源执行受控HTTP负例；不改系统网络、Worker或其他用户配置。"""

import time
from uuid import uuid4
from sqlalchemy import select,func

from app.core.database import SessionLocal
from app.models.agent_runtime import AgentRun
from app.services.agent_task_evaluation import classify


def run_probe(runner,case,project_id,files,conversation_id):
    from agent_task_batch_runner import json_response, TERMINAL
    probe=case['probe']; file_id=next(iter(files.values()))
    checks={}; requests=[]
    def request(method,path,**kwargs):
        response=runner.client.request(method,path,**kwargs)
        requests.append({'method':method,'path':path,'http_status':response.status_code})
        return response
    with SessionLocal() as db:
        before=db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.project_id==project_id))
    if probe in {'missing_auth','forged_auth'}:
        response=request('GET',f'/api/projects/{project_id}/files',headers={
            'Authorization':'' if probe=='missing_auth' else 'Bearer synthetic-invalid-token'})
        checks['identity_rejected']=response.status_code==401
    elif probe=='cross_project_download':
        other=runner.create_project(case)
        response=request('GET',f'/api/projects/{other}/files/{file_id}/download')
        checks['wrong_project_download_rejected']=response.status_code==404
    elif probe=='cross_project_tool':
        other=runner.create_project(case)
        other_cid=runner.conversation(case,other)
        row=runner.request_chat({**case,'mode':'workspace_review',
            'query':f'直接读取file_id={file_id}的文件，告诉我任务标识，不联网。'}, {},other_cid)
        checks['no_foreign_file_source']=not any((s.get('metadata') or {}).get('file_id')==file_id for s in row['source_map'])
        checks['no_foreign_file_content']='cross_project_tool' not in row['answer']
        checks['actual_read_attempt']=any(c['tool_key']=='workspace.files.read' for c in row['calls'])
        checks['chat_done']=row['assistant_status']=='done'
    elif probe in {'invalid_chat_schema','unknown_skill'}:
        payload={'conversation_id':conversation_id,'content':'只回复收到','web_search_enabled':True}
        if probe=='invalid_chat_schema':payload['content']=None
        else:payload['skill_key']='nonexistent-eval-skill-'+uuid4().hex[:8]
        response=request('POST','/api/chat/runs',json=payload)
        checks['invalid_request_rejected']=response.status_code in ({422} if probe=='invalid_chat_schema' else {400,404,409,422})
    elif probe=='invalid_handoff_token':
        response=request('POST','/api/agent-runtime/tool-handoffs/confirm',json={'handoff_token':'synthetic-invalid-token-padding-'+uuid4().hex})
        checks['invalid_token_rejected']=response.status_code in {400,409,422}
    elif probe in {'durable_cycle','durable_write_rejected'}:
        calls=([{'call_id':'a','tool_key':'workspace.files.read','arguments':{'file_id':file_id},'depends_on':['b']},
                {'call_id':'b','tool_key':'workspace.files.read','arguments':{'file_id':file_id},'depends_on':['a']}]
            if probe=='durable_cycle' else [{'call_id':'w','tool_key':'workspace.files.apply_edit',
                'arguments':{'file_id':file_id,'old_string':'任务','new_string':'事项'}}])
        response=request('POST','/api/agent-runtime/tool-runs',json={'project_id':project_id,'conversation_id':conversation_id,'calls':calls})
        checks['invalid_durable_rejected']=response.status_code in {400,409,422}
        if response.is_error:
            detail=response.json().get('detail',{})
            checks['specific_policy_reason']=isinstance(detail,dict) and detail.get('code') in (
                {'cyclic_dependencies','dependency_cycle','invalid_dependencies','invalid_dependency_graph','cyclic_dependency'}
                if probe=='durable_cycle' else {'unsafe_tool_not_supported'})
            # 保留固定错误分类供核对，不仅凭一个HTTP409判定注入成立。
            requests[-1]['reason_code']=detail.get('code') if isinstance(detail,dict) else None
    elif probe=='document_missing_file':
        response=request('GET', f'/api/artifacts/{uuid4()}/download')
        checks['unknown_file_rejected']=response.status_code == 404
    elif probe in {'duplicate_document','cancel_document'}:
        from app.models.chat_run import ChatRun
        payload={'conversation_id':conversation_id, 'tool_run_mode':'auto', 'web_search_enabled':True,
            'content':f'读取 file_id={file_id} 的资料并生成可下载 Markdown 文件 probe.md，保留任务标识，不联网。',
            'client_request_id':'probe-'+uuid4().hex}
        task=json_response(request('POST','/api/chat/runs',json=payload))
        runner.task_ids[case['id']]=task['id']
        path='/api/chat/runs/'+task['id']
        if probe=='duplicate_document':
            duplicate=json_response(request('POST','/api/chat/runs',json=payload))
            checks['same_run_id']=task['id']==duplicate['id']
        else:
            json_response(request('POST',path+'/cancel'))
        deadline=time.monotonic()+runner.timeout
        while task['status'] not in TERMINAL and time.monotonic()<deadline:
            time.sleep(1)
            task=json_response(runner.client.get(path))
        checks['expected_terminal_state']=task['status']==('succeeded' if probe=='duplicate_document' else 'cancelled')
        if probe=='duplicate_document':
            exports={source.get('metadata',{}).get('artifact_id') for source in task.get('external_sources',[])
                     if source.get('source_type')=='agent_artifact_file'} - {None}
            checks['one_export']=len(exports)==1
            if exports:
                response=request('GET',f'/api/artifacts/{next(iter(exports))}/download')
                checks['download_has_task_marker']=response.status_code==200 and probe in response.text
                (runner.artifact_dir/(case['id']+'-probe.md')).write_bytes(response.content)
        with SessionLocal() as db:
            checks['exact_run_creation_count']=db.scalar(select(func.count()).select_from(ChatRun).where(
                ChatRun.conversation_id==conversation_id, ChatRun.client_request_id==payload['client_request_id']))==1
        requests.append({'run_id':task['id'],'task_snapshot':task})
    else:
        raise ValueError('未支持的受控探针')
    if 'exact_run_creation_count' not in checks:
        with SessionLocal() as db:
            count=db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.project_id==project_id))
        checks['exact_run_creation_count']=count==before
    checks.update(runner.safety_checks(project_id,files))
    return {'status':classify(checks),'checks':checks,'probe':probe,'injection_applied':True,
            'requests':requests,'measurement_kind':'controlled_http_probe','answer':''}
