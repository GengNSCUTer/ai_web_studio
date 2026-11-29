"""统一调用第一阶段真实验收：在线模型、三类业务、实际Worker、浏览器和产物。"""

import argparse
import io
import json
from chat_sse_client import chat_response, sse_events
from pathlib import Path
import sys
import time
from uuid import uuid4

import httpx
from docx import Document

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def run(output, *, artifact_review=False):
    from sqlalchemy import delete, select, text
    from app.core.database import SessionLocal
    from app.models.agent_runtime import AgentRun, AgentStep
    from app.models.project import Project
    from stage46a_real_e2e import prepare_fixture, cleanup
    from playwright.sync_api import sync_playwright, expect

    token, uid, pid, fid, _ = prepare_fixture()
    with SessionLocal() as db:
        model_name = db.get(Project, pid).default_model
    report = {"scope": "共用调用内核三路径业务回归，不是恢复率或容量评测", "cases": [], "passed": False}
    errors = []

    def save():
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        with httpx.Client(base_url="http://127.0.0.1:32007", timeout=240,
                          headers={"Authorization": f"Bearer {token}"}) as client:
            def api(path, body=None):
                response = client.get("/api" + path) if body is None else client.post("/api" + path, json=body)
                response.raise_for_status()
                return response.json()

            def terminal(path, *, nested=False):
                deadline = time.monotonic() + 240
                while time.monotonic() < deadline:
                    state = api(path)
                    status = state["run"]["status"] if nested else state["status"]
                    if status not in {"queued", "running"}:
                        assert status == "succeeded", f"任务未成功：{status}"
                        return state
                    time.sleep(.5)
                raise AssertionError("任务超过业务验收时限")

            cid = api("/conversations", {"project_id": pid, "title": "调用内核三路径回归",
                "model_name": model_name})["id"]
            started = time.monotonic()
            response = chat_response(client, "/api/chat/runs", json={"conversation_id": cid,
                "tool_run_mode": "guided_research", "web_search_enabled": True,
                "content": "请先搜索定位stage46a-readme.md，再用文件工具读取正文，逐字引用第一行，说明用途。只读，不联网。"})
            response.raise_for_status()
            events = sse_events(response.text)
            chat = api("/chat/runs/" + response.headers["x-chat-run-id"])
            assert chat["status"] == "succeeded" and "# 阶段 4.6A 临时文件" in chat["content"]
            assert events[-1]["type"] == "done"
            with SessionLocal() as db:
                agent = db.scalar(select(AgentRun).where(AgentRun.chat_run_id == chat["id"]))
                steps = list(db.scalars(select(AgentStep).where(AgentStep.run_id == agent.id, AgentStep.sequence > 0)))
                assert {"workspace.files.search", "workspace.files.read"} <= {s.tool_key for s in steps}
                assert all(s.status == "succeeded" and s.attempts == 1 for s in steps)
                report["native_checkpoints"] = db.scalar(text("SELECT count(*) FROM aiws_graph.checkpoints c "
                    "JOIN aiws_graph.runtime_threads t USING(thread_id) WHERE t.run_id=:id"), {"id": agent.id})
                assert report["native_checkpoints"] > 0
            report["cases"].append({"name": "chat_search_read_answer", "passed": True,
                "elapsed_ms": round((time.monotonic() - started) * 1000), "steps": len(steps),
                "answer_chars": len(chat["content"]), "model": model_name})
            save()

            started = time.monotonic()
            preview = api("/agent-runtime/tool-handoffs/preview", {"project_id": pid, "conversation_id": cid,
                "calls": [{"call_id": "read", "tool_key": "workspace.files.read", "arguments": {"file_id": fid}}]})
            body = {"handoff_token": preview["handoff_token"]}
            handoff = api("/agent-runtime/tool-handoffs/confirm", body)
            assert api("/agent-runtime/tool-handoffs/confirm", body)["id"] == handoff["id"]
            state = terminal("/agent-runtime/runs/" + handoff["id"], nested=True)
            assert len(state["artifacts"]) == 1 and state["steps"][0]["attempts"] == 1
            assert state["latest_audit_event"]["event_types"] and "checkpoint" not in state
            report["cases"].append({"name": "durable_confirm_worker_result", "passed": True,
                "elapsed_ms": round((time.monotonic() - started) * 1000), "duplicate_confirm": "same_run"})
            save()

            started = time.monotonic()
            response = chat_response(client, "/api/chat/runs", json={"conversation_id": cid,
                "tool_run_mode": "auto", "web_search_enabled": True,
                "content": f"读取 file_id={fid}，根据资料生成一份可下载 Word 文件 工作区文件使用说明.docx，"
                           "保留用途、安全边界及来源文件名。不要联网，不要改写工作区文件。"})
            response.raise_for_status()
            document = api("/chat/runs/" + response.headers["x-chat-run-id"])
            assert document["status"] == "succeeded"
            exported = next(source["metadata"] for source in document["external_sources"]
                            if source["source_type"] == "agent_artifact_file")
            response = client.get(f"/api/artifacts/{exported['artifact_id']}/download")
            response.raise_for_status()
            body = "\n".join(paragraph.text for paragraph in Document(io.BytesIO(response.content)).paragraphs)
            assert "stage46a-readme.md" in body and "工作区" in body
            with SessionLocal() as db:
                artifact_run_id = db.scalar(select(AgentRun.id).where(AgentRun.chat_run_id == document["id"]))
            report["cases"].append({"name": "agent_artifact_export", "passed": True,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
                "docx_bytes": len(response.content), "download_requires_approval": False})
            save()

            if artifact_review:
                import asyncio
                from app.services.tools.executor import ToolExecutor
                from app.services.tools.schemas import PlannedToolCall
                from app.services.tools.catalog import ToolCatalog
                with SessionLocal() as db:
                    document_steps = {s.id: s.attempts for s in db.scalars(select(AgentStep).where(AgentStep.run_id == artifact_run_id))}
                    executor = ToolExecutor(db=db, user_id=uid, project_id=pid, catalog=ToolCatalog(db=db,user_id=uid,project_id=pid),
                        original_task="允许使用在线语义Embedding查找当前项目的历史报告预览")
                    result, _ = asyncio.run(executor.execute(PlannedToolCall("semantic-history", "agent.artifacts.list",
                        "agent_runtime", "agent_artifact", "历史产物", 1, "真实语义验收",
                        arguments={"query":"工作区文件使用说明", "semantic":True, "artifact_type":"exported_file"})))
                    assert result.status == "success" and result.sources
                    entries = result.sources[0].metadata["raw"]["artifacts"]
                    assert any(item["run_id"] == artifact_run_id for item in entries)
                    # 业务是否命中与模型是否真的调用分开核验：直接收集内置Provider诊断。
                    from app.services.artifact_semantic_ranker import ArtifactSemanticRanker
                    scores, retrieval = asyncio.run(ArtifactSemanticRanker().rank(user_id=uid,
                        query="工作区文件使用说明", previews=[(exported["artifact_id"], "工作区文件用途与安全边界说明")]))
                    assert retrieval == "online_semantic_and_local_terms" and scores
                    db.commit()
                # 新会话未提供旧Run/Step/Artifact ID，由Planner自行list→read。
                upgrade = client.post("/api/tools/skills/agent.artifact-review/upgrade")
                upgrade.raise_for_status()
                history_cid = api("/conversations", {"project_id":pid,"title":"历史文档复用验收",
                    "model_name":model_name})["id"]
                response = chat_response(client, "/api/chat/runs", json={"conversation_id":history_cid,
                    "web_search_enabled":True,"tool_run_mode":"guided_research","skill_key":"agent.artifact-review",
                    "content":"请查找当前项目此前生成的导出文件产物，先列出历史产物，再读取其中的文件正文，总结用途和安全边界。不要重跑文档生成，不要联网，只使用本地产物工具。"})
                response.raise_for_status()
                history_chat = api("/chat/runs/" + response.headers["x-chat-run-id"])
                assert history_chat["status"] == "succeeded" and "只读" in history_chat["content"]
                with SessionLocal() as db:
                    runtime = db.scalar(select(AgentRun).where(AgentRun.chat_run_id == history_chat["id"]))
                    history_steps = list(db.scalars(select(AgentStep).where(AgentStep.run_id == runtime.id, AgentStep.sequence > 0)))
                    assert {"agent.artifacts.list","agent.artifacts.read"} <= {s.tool_key for s in history_steps}
                    assert document_steps == {s.id:s.attempts for s in db.scalars(select(AgentStep).where(AgentStep.run_id == artifact_run_id))}
                report["cases"].append({"name":"history_artifact_discovery_and_reuse", "passed":True,
                    "online_embedding":retrieval,"new_chat_without_old_ids":True,"document_stages_reexecuted":0,
                    "answer_chars":len(history_chat["content"])})
                save()

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1440, "height": 1000})
                context.add_cookies([{"name": "aiws_token", "value": token, "url": "http://127.0.0.1:32008",
                    "httpOnly": True, "sameSite": "Lax"}])
                page = context.new_page()
                page.on("pageerror", lambda _: errors.append("pageerror"))
                page.on("console", lambda m: errors.append("console_error") if m.type == "error" else None)
                page.goto(f"http://127.0.0.1:32008/chat?conversation={cid}", wait_until="networkidle")
                expect(page.get_by_placeholder("输入你的问题")).to_be_visible()
                panel = page.locator("details.reasoning-panel").filter(has_text="tool_persistence").first
                panel.locator(":scope > summary").click()
                panel.get_by_role("button", name="查看持久化步骤").click()
                expect(panel.get_by_role("button", name="刷新持久化步骤")).to_be_visible()
                with page.expect_download() as pending:
                    page.get_by_role("link", name="下载文件", exact=True).last.click()
                assert pending.value.path().read_bytes().startswith(b"PK")
                assert not errors, "浏览器发生运行错误"
                context.close()
                browser.close()
            report["browser"] = {"persistent_steps": True, "document_download_card": True, "errors": len(errors)}
        report["passed"] = True
        return report
    except Exception as exc:
        report["error_type"] = type(exc).__name__
        raise
    finally:
        save()
        # 固定后台任务直接引用会话，先删本次任务；Chat自身通过会话级联清理。
        with SessionLocal() as db:
            db.execute(delete(AgentRun).where(AgentRun.project_id == pid, AgentRun.chat_run_id.is_(None)))
            db.commit()
        cleanup(user_id=uid, project_id=pid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--artifact-review", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.output, artifact_review=args.artifact_review), ensure_ascii=False))
