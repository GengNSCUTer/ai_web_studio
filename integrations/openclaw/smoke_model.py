"""隔离验收专用的本机 Chat Completions 模拟服务。仅用于可覆盖的测试报告。"""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import time


def next_action(messages):
    context = {}
    for message in reversed(messages):
        text = message.get("content")
        if message["role"] == "user" and isinstance(text, str) and '{"goal":' in text:
            context, _ = json.JSONDecoder().raw_decode(text[text.index('{"goal":'):])
            break
    report = context.get("report_file_id")
    if not report or "receipts" in context:
        return None
    results = [m["content"] for m in messages if m["role"] == "tool"]
    files = [key for key in context["files"] if key != report] + [report]
    if len(results) < len(files):
        name = "studio_project"
        params = dict(action="read_file", arguments={"file_id": files[len(results)]})
    elif len(results) == len(files):
        name = "studio_document"
        params = dict(action="update_report", arguments={
            "content": "## 测试报告", "expected_revision_id": json.loads(results[-1])["data"]["revision_id"],
        })
    else:
        return None
    return dict(id=f"call_{len(results)}", index=0, type="function",
                function=dict(name=name, arguments=json.dumps(params)))


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= 8 << 20:
            return self.send_error(413)
        try:
            request = json.loads(self.rfile.read(size))
            names = {tool["function"]["name"] for tool in request["tools"]}
            if request["model"] != "mock" or len(names) != 7 or not all(n.startswith("studio_") for n in names):
                return self.send_error(400)
            call = next_action(request["messages"])
        except (KeyError, ValueError, TypeError):
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        delta = dict(role="assistant", tool_calls=[call]) if call else dict(role="assistant", content="studio-smoke")
        for chunk in (delta, {}):
            finish = None if chunk else ("tool_calls" if call else "stop")
            frame = dict(id="example", model="mock", created=int(time.time()), object="chat.completion.chunk",
                         choices=[dict(index=0, delta=chunk, finish_reason=finish)])
            if not chunk:
                frame["usage"] = dict(prompt_tokens=123, completion_tokens=6, total_tokens=129)
            self.wfile.write(("data: " + json.dumps(frame) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 38974), Handler).serve_forever()
