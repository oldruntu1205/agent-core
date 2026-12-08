"""模拟 ACP agent：用来在没装真实 harness 时验证适配器"""
import json, sys

def send(m): sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
def recv(): return json.loads(sys.stdin.readline())
_id = 1000
def call(method, params):
    global _id; _id += 1
    send({"jsonrpc": "2.0", "id": _id, "method": method, "params": params})
    while True:
        m = recv()
        if m.get("id") == _id: return m

while line := sys.stdin.readline():
    m = json.loads(line); mid, meth, p = m.get("id"), m.get("method"), m.get("params", {})
    if meth == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": False}, "authMethods": []}})
    elif meth == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1"}})
    elif meth == "session/prompt":
        sid = p["sessionId"]; up = lambda u: send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})
        up({"sessionUpdate": "plan", "entries": [{"content": "读文件"}, {"content": "回答"}]})
        r1 = call("session/request_permission", {"sessionId": sid, "toolCall": {"toolCallId": "t1", "title": "读取 README", "kind": "read", "locations": [{"path": p["prompt"][-1]["text"]}]},
             "options": [{"optionId": "y", "name": "Allow", "kind": "allow_once"}, {"optionId": "n", "name": "Reject", "kind": "reject_once"}]})
        r2 = call("session/request_permission", {"sessionId": sid, "toolCall": {"toolCallId": "t2", "title": "rm -rf /", "kind": "execute"},
             "options": [{"optionId": "y", "name": "Allow", "kind": "allow_once"}, {"optionId": "n", "name": "Reject", "kind": "reject_once"}]})
        rd = call("fs/read_text_file", {"sessionId": sid, "path": p["prompt"][-1]["text"], "line": 1, "limit": 1})
        bad = call("fs/read_text_file", {"sessionId": sid, "path": "/etc/passwd"})
        up({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"读权限={r1['result']['outcome']['optionId']} "}})
        up({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"执行权限={r2['result']['outcome']['optionId']} "}})
        up({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"首行={rd['result']['content'].strip()!r} 越界读取={'被拒' if 'error' in bad else '成功'}"}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
