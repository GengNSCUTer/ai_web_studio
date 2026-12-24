"""同一固定工具候选集：旧规则、修复规则降级、真实在线语义混合对比。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import statistics
import subprocess
import sys
import time
import types
from pathlib import Path

from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.core.database import SessionLocal  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.tools.catalog import ToolCatalog  # noqa: E402
from app.services.tools.schemas import ToolDefinition  # noqa: E402
from app.services.tools.selector import ToolCandidateSelector  # noqa: E402
from app.services.tools.semantic_retrieval import ToolSemanticRetriever  # noqa: E402


def baseline_class(commit: str):
    code = subprocess.check_output(['git', 'show', f'{commit}:backend/app/services/tools/selector.py'], cwd=ROOT, text=True)
    module = types.ModuleType('candidate_baseline_' + commit[:10])
    sys.modules[module.__name__] = module
    exec(compile(code, 'baseline_selector.py', 'exec'), module.__dict__)
    return module.ToolCandidateSelector


def previous_retriever(commit, user_id):
    """直接执行指定Git版本的独立检索类，保留真实旧实现作同题对照。"""
    code = subprocess.check_output(['git', 'show', f'{commit}:backend/app/services/tools/semantic_retrieval.py'], cwd=ROOT, text=True)
    module = types.ModuleType('semantic_baseline_' + commit[:10])
    sys.modules[module.__name__] = module
    exec(compile(code, 'baseline_semantic.py', 'exec'), module.__dict__)
    return module.ToolSemanticRetriever(user_id=user_id)


def catalog_for(case: dict):
    catalog = ToolCatalog()
    if case.get('custom_tool'):
        tool = ToolDefinition(provider='test_mcp', source_type='mcp_server', **case['custom_tool'])
        catalog._definitions[tool.tool_key] = tool
    return catalog


def measure(case: dict, tools: list, trace: dict, elapsed: float) -> dict:
    keys = {tool.tool_key for tool in tools}
    required = case.get('required', [])
    hits = sum(bool(keys.intersection(group)) for group in required)
    coarse_keys = (trace.get('retrieval') or {}).get('coarse_tool_keys')
    coarse_hits = (sum(bool(set(coarse_keys).intersection(group)) for group in required)
                   if coarse_keys is not None else None)
    forbidden = keys.intersection(case.get('forbidden', []))
    forbidden.update(tool.tool_key for tool in tools if tool.category in case.get('forbidden_categories', []))
    if 'allowed' in case:
        forbidden.update(keys-set(case['allowed']))
    return dict(id=case['id'], group=case['group'], query=case['query'], keys=[tool.tool_key for tool in tools],
                hits=hits, coarse_hits=coarse_hits, required_groups=len(required), complete=hits == len(required),
                forbidden=sorted(forbidden), empty_correct=not keys if case.get('empty') else None,
                elapsed_ms=round(elapsed, 2), retrieval=trace.get('retrieval'), candidates=trace.get('candidates'),
                stages=trace.get('stages'))


def summary(rows: list[dict]) -> dict:
    positive = [row for row in rows if row['required_groups']]
    negative = [row for row in rows if row['empty_correct'] is not None]
    elapsed = sorted(row['elapsed_ms'] for row in rows)
    coarse = [row for row in positive if row.get('coarse_hits') is not None]
    return dict(cases=len(rows), positive_cases=len(positive), required_groups=sum(row['required_groups'] for row in positive),
        coarse_recall_at_30=(round(sum(row['coarse_hits'] for row in coarse) / sum(row['required_groups'] for row in coarse), 4)
                             if coarse else None),
        tool_group_recall_at_6=round(sum(row['hits'] for row in positive)/sum(row['required_groups'] for row in positive), 4),
        complete_coverage=round(sum(row['complete'] for row in positive)/len(positive), 4),
        empty_correct=sum(row['empty_correct'] for row in negative), empty_cases=len(negative),
        forbidden_leak_cases=sum(bool(row['forbidden']) for row in rows),
        mean_ms=round(statistics.mean(elapsed), 1), p95_ms=elapsed[min(len(elapsed)-1, int(len(elapsed)*.95))],
        semantic_successes=sum((row.get('retrieval') or {}).get('mode') == 'hybrid' for row in rows),
        semantic_errors=sum((row.get('retrieval') or {}).get('fallback_reason') in {
            'embedding_timeout','embedding_unavailable','index_or_embedding_unavailable'} for row in rows))


async def offline_auto_case(case):
    """捕获 Auto 真正渲染的请求。用目录中的精确标识测试可达性，不执行任何工具。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services.tools.action_guard import ActionScope, ToolActionGuard
    from app.services.tools.agent_planning import decide_agent_step
    from app.services.tools.planner import LLMToolPlanner, PlannerRuntime
    from app.services.tools.run_policy import resolve_tool_run_policy

    query, catalog = case['query'], catalog_for(case)
    allowed = set(case['allowed']) if 'allowed' in case else None
    provider = SimpleNamespace(complete_chat=AsyncMock(return_value='{"action":"finish"}'))
    planner = LLMToolPlanner(catalog=catalog, chat_provider=provider)
    scope = ActionScope(query, confirmed_tool_keys=frozenset(allowed or ()))
    service = SimpleNamespace(db=None, registry=catalog, run_policy=resolve_tool_run_policy('auto'),
                              executor=SimpleNamespace(action_guard=ToolActionGuard(scope)))
    skill = SimpleNamespace(allowed_tool_keys=allowed, planner_instructions=()) if allowed is not None else None
    context = SimpleNamespace(query=query, enabled=case.get('enabled', True), skill_context=skill,
                              recent_messages=case.get('history', []), service=service, persistence=None)
    start = time.perf_counter()
    tools, trace = await planner.candidate_selector.select_async(query=query, enabled=context.enabled,
        allowed_tool_keys=allowed, recent_messages=context.recent_messages)
    rules = measure(case, tools, trace, (time.perf_counter() - start) * 1000)

    async def render(focus=''):
        provider.complete_chat.reset_mock()
        agent = dict(clock_date='2026-12-24', planning_tokens=0, compactions=0, focus=focus)
        state = dict(agent_state=agent, routed_query=query, sources=[], observations=[], round_index=1)
        await decide_agent_step(planner, state, context, PlannerRuntime('test', '', None, 'test', 8192, 512))
        if not provider.complete_chat.await_count:
            return [], []
        payload = json.loads(provider.complete_chat.await_args.kwargs['messages'][-1]['content'])
        return [[row['tool_key'] for row in payload.get(section, [])] for section in ('tools', 'catalog')]

    start = time.perf_counter()
    schemas, directory = await render()
    initial = measure(case, [catalog.get(k) for k in schemas], {}, (time.perf_counter() - start) * 1000)
    expanded = []
    for key in directory:
        if any(key in group and not set(schemas).intersection(group) for group in case.get('required', [])):
            disclosed, _ = await render(key)
            if key not in disclosed:
                raise RuntimeError(f"{case['id']}: 目录中的目标能力不能按需展开")
            expanded.append(key)
    upper = measure(case, [catalog.get(k) for k in schemas + directory], {}, (time.perf_counter() - start) * 1000)
    return dict(rules_fallback=rules, initial_schema=initial, directory_upper_bound=dict(upper, expanded=expanded))


async def evaluate_offline_auto(output, gold_path):
    gold = json.loads(gold_path.read_text())
    results = [await offline_auto_case(case) for case in gold['cases']]
    rows = {name: [row[name] for row in results] for name in results[0]}
    totals = {name: summary(values) for name, values in rows.items()}
    for name, values in rows.items():
        totals[name]['covered_groups'] = sum(row['hits'] for row in values)
        totals[name]['covered_cases'] = sum(row['complete'] and bool(row['required_groups']) for row in values)
        if name != 'rules_fallback':
            totals[name].pop('tool_group_recall_at_6')
    result = dict(version=gold['version'], gold_sha256=hashlib.sha256(gold_path.read_bytes()).hexdigest(),
        mode='offline_auto', annotation='仅使用测试目录与原问题权限，未连接账户、数据库、模型或网络。'
        '目录项由已知目标精确展开，表示可达性上限，不能推断真实模型命中率、任务成功率或联网授权。',
        summaries=totals, cases=rows)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(totals, ensure_ascii=False))


async def evaluate(output: Path, gold_path: Path, comparison_commit: str | None = None):
    gold = json.loads(gold_path.read_text())
    old_class = baseline_class(gold['baseline_commit'])
    with SessionLocal() as db:
        user_id = db.scalar(select(User.id).where(User.email == '1528713326@qq.com'))
    if not user_id:
        raise RuntimeError('固定测试账号不存在。')
    semantic = ToolSemanticRetriever(user_id=user_id)
    rows = {name: [] for name in ('baseline', 'rules_fallback', 'hybrid')}
    if comparison_commit:
        previous_class = baseline_class(comparison_commit)
        previous_semantic = previous_retriever(comparison_commit, user_id)
        rows['previous_hybrid'] = []
    for case in gold['cases']:
        catalog = catalog_for(case)
        args = dict(query=case['query'], enabled=case.get('enabled', True),
            allowed_tool_keys=set(case['allowed']) if 'allowed' in case else None, recent_messages=case.get('history', []))
        selectors = [('baseline', old_class(catalog)), ('rules_fallback', ToolCandidateSelector(catalog)),
                     ('hybrid', ToolCandidateSelector(catalog, semantic_retriever=semantic))]
        if comparison_commit:
            selectors.insert(2, ('previous_hybrid', previous_class(catalog, semantic_retriever=previous_semantic)))
        for name, selector in selectors:
            start = time.perf_counter()
            tools, trace = await selector.select_async(**args) if name in {'hybrid', 'previous_hybrid'} else selector.select(**args)
            rows[name].append(measure(case, tools, trace, (time.perf_counter()-start)*1000))
        print(json.dumps({'completed':case['id'], 'old_hit':rows['baseline'][-1]['complete'],
                          'new_hit':rows['hybrid'][-1]['complete']}, ensure_ascii=False), flush=True)
    result = dict(version=gold['version'], gold_sha256=hashlib.sha256(gold_path.read_bytes()).hexdigest(),
                  baseline_commit=gold['baseline_commit'], comparison_commit=comparison_commit, annotation=gold['annotation'],
                  summaries={name: summary(values) for name, values in rows.items()},
                  groups={name: {group: summary([row for row in values if row['group']==group])
                           for group in sorted({row['group'] for row in values}) if any(row['required_groups'] for row in values if row['group']==group)}
                          for name,values in rows.items()}, cases=rows)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps(result['summaries'], ensure_ascii=False), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path)
    parser.add_argument('--offline-auto', action='store_true', help='离线检查首轮 Schema 和目录可达上限，不调用模型或工具')
    parser.add_argument('--gold', type=Path, default=ROOT/'backend/evals/tool_candidate_gold_set.json')
    parser.add_argument('--comparison-commit', help='额外执行此版本的真实旧语义检索，与本轮同题对照')
    arguments = parser.parse_args()
    if arguments.offline_auto:
        if arguments.comparison_commit:
            parser.error('--offline-auto 不使用在线语义基线，不能指定 --comparison-commit')
        target = arguments.output or ROOT/'.runtime'/f'{arguments.gold.stem}-offline-auto.json'
        asyncio.run(evaluate_offline_auto(target, arguments.gold))
    else:
        target = arguments.output or ROOT/'backend/evals/results/tool_candidate_v3_2026-10-11.json'
        asyncio.run(evaluate(target, arguments.gold, arguments.comparison_commit))
