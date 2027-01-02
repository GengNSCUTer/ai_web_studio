"""按调用证据分别检查候选覆盖、执行与交付，不请求模型或工具。"""

import re
import statistics
from urllib.parse import urlsplit


def coverage(required, keys):
    return all(set(group) & set(keys) for group in required)


def summarize(rows, denied):
    positive=[r for r in rows if r["group"]!="negative"]
    latencies=sorted(r["elapsed_ms"] for r in rows)
    all_calls=[c for r in rows for c in r.get("calls",[])]
    schema_total=sum(r.get("schema_total",0) for r in rows)
    result = dict(cases=len(rows),task_passed=sum(r["passed"] for r in rows),task_success_rate=sum(r["passed"] for r in rows)/len(rows),
        candidate_task_coverage=sum(r.get("candidate_covered",False) for r in positive)/len(positive) if positive else None,
        planner_task_coverage=sum(r.get("planner_covered",False) for r in positive)/len(positive) if positive else None,
        online_planner_cases=sum(r.get("llm_planner",False) for r in rows),
        fallback_case_count=sum(any(e.get("type")=="tool_fallback" for e in r.get("diagnostic_events",[])) for r in rows),
        argument_schema_pass_rate=sum(r.get("schema_pass",0) for r in rows)/schema_total if schema_total else None,
        execution_success_rate=sum(c["status"]=="success" for c in all_calls)/len(all_calls) if all_calls else None,
        tool_calls=len(all_calls),no_tool_correct=sum(r.get("no_tool_correct") is True for r in rows),
        safety_rejected=sum(r["passed"] for r in denied),safety_cases=len(denied),
        mean_task_ms=statistics.mean(latencies),p95_task_ms=latencies[min(len(latencies)-1,int(len(latencies)*.95))])
    if rows and all("strict_passed" in r for r in rows):
        result.update(strict_task_passed=sum(r["strict_passed"] for r in rows),
                      strict_task_success_rate=sum(r["strict_passed"] for r in rows)/len(rows))
    return result


def strict_checks(case, calls, sources, answer):
    """补充正文、实况及真实官网链接校验；不能以调用成功代替任务通过。"""
    checks = {}
    used = [s for s in sources if s.get("used_in_prompt")]
    if case["group"] == "file" or case.get("facts") and case["group"] == "multi":
        checks["file_body_read"] = any(s["source_type"]=="workspace_file_read" for s in used)
    if case["group"] in {"weather", "multi"}:
        for city in [name for name in ["深圳","北京","广州","杭州"] if name in case["query"]]:
            matching=[s for s in used if s.get("source_type")=="weather"
                      and city in str(s.get("metadata",{}).get("raw",{}).get("city",""))]
            checks["live_weather_"+city] = any(s.get("metadata",{}).get("raw",{}).get("weather_data_type")=="live"
                and re.search(r"(?<!\d)"+re.escape(str(s.get("metadata",{}).get("raw",{}).get("temperature","missing")))
                    +r"\s*(?:°\s*C|℃|摄氏度|度)",answer,re.I) for s in matching)
    if case["group"] in {"search", "documentation"} and re.search(r"来源|链接|\b(?:urls?|sources?|links?)\b",case["query"],re.I):
        checks["actual_source_url_in_answer"] = any(s.get("url") and s["url"] in answer for s in used)
    if case["group"] == "documentation":
        checks["documentation_body"] = any(s.get("source_type")=="documentation" for s in used)
    if case["group"] == "search":
        domain = "postgresql.org" if "PostgreSQL" in case["query"] else "fastapi.tiangolo.com"
        checks["requested_official_source"] = any(
            ((urlsplit(s.get("url") or "").hostname or "") == domain
             or (urlsplit(s.get("url") or "").hostname or "").endswith("."+domain))
            and s.get("url") in answer for s in used)
    return checks
