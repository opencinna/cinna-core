#!/usr/bin/env python3
"""A fake ``opencode acp``: JSON-RPC 2.0 over stdio, one message per line.

Used by ``tests/unit/test_opencode_acp_client.py`` to drive ``AcpClient`` and
``OpenCodeAdapter`` without OpenCode, a provider or a model. Standard library
only; single-threaded (every step is triggered by a message it reads).

Environment:
    FAKE_ACP_SCENARIO  path to a JSON scenario, re-read on every request, so a
                       test can change the next turn's behaviour between turns
    FAKE_ACP_LOG       JSONL file; every received message is appended as
                       {"pid", "t", "recv": <message>}, plus {"pid", "t", "event"}
                       lines for process start / initialize answered

Scenario keys (all optional):
    exit_first_n, counter_file  exit(3) before reading anything on the first N
                                spawns (counted in counter_file)
    init_delay                  seconds to wait before answering initialize
    agent_version               agentInfo.version answered on initialize (default 2.2.5)
    ignore_sigterm              keep running on SIGTERM
    grandchild                  argv of a child spawned at start (same process
                                group); its pid is logged as event "grandchild"
    known_sessions              ids session/load accepts (others: -32602); a
                                load first replays two session/update chunks
    prompt                      how session/prompt behaves:
        mode: "text" (default) | "question" | "deny" | "hang" | "fs"
        deny_times: in "deny" mode, ask (and end cancelled) only on the first
                    N prompts of the process, then answer as "text"
        text: reply text (default "Hello from fake")
        usage: prompt-answer usage object, or null for none
        cost_step: added to the session's running cost; a usage_update with
                   the new total is sent before the answer (omit for none)
"""

import json
import os
import signal
import subprocess
import sys
import time

PID = os.getpid()
LOG = os.environ.get("FAKE_ACP_LOG")
SCENARIO = os.environ.get("FAKE_ACP_SCENARIO")

QUESTION_REQUEST_ID = 900
PERMISSION_REQUEST_ID = 901
FS_REQUEST_ID = 902


def scenario() -> dict:
    if not SCENARIO:
        return {}
    try:
        with open(SCENARIO, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def log(entry: dict) -> None:
    if not LOG:
        return
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": PID, "t": time.time(), **entry}) + "\n")


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def result(request_id, value) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "result": value})


def error(request_id, code: int, message: str) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def update(session_id: str, body: dict) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": body}})


def text_chunk(session_id: str, text: str, message_id: str = "msg_fake") -> None:
    update(session_id, {"sessionUpdate": "agent_message_chunk", "messageId": message_id,
                        "content": {"type": "text", "text": text}})


def main() -> None:
    sc = scenario()
    counter_file = sc.get("counter_file")
    if counter_file and sc.get("exit_first_n"):
        try:
            count = int(open(counter_file).read() or 0)
        except (OSError, ValueError):
            count = 0
        with open(counter_file, "w") as fh:
            fh.write(str(count + 1))
        if count < int(sc["exit_first_n"]):
            log({"event": "early_exit"})
            sys.exit(3)

    if sc.get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if sc.get("grandchild"):
        child = subprocess.Popen(sc["grandchild"])
        log({"event": "grandchild", "child_pid": child.pid})
    log({"event": "start"})

    sessions: dict[str, float] = {}  # session id -> running cost
    counter = 0
    pending_prompt = None  # (request id, session id, prompt scenario)
    reprompt_waiting = None
    denied = 0

    def finish(request_id, session_id, prompt, stop_reason="end_turn", extra_text=None):
        if extra_text:
            text_chunk(session_id, extra_text)
        if prompt.get("cost_step") is not None:
            sessions[session_id] = sessions.get(session_id, 0.0) + float(prompt["cost_step"])
            update(session_id, {"sessionUpdate": "usage_update", "used": 100, "size": 1000,
                                "cost": {"amount": sessions[session_id], "currency": "USD"}})
        answer = {"stopReason": stop_reason}
        usage = prompt.get("usage", {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15, "cachedReadTokens": 2})
        if usage is not None:
            answer["usage"] = usage
        result(request_id, answer)

    for raw in sys.stdin:
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        log({"recv": msg})
        method = msg.get("method")
        params = msg.get("params") or {}
        sc = scenario()

        if method is None:  # a response to one of our requests
            if pending_prompt is None:
                continue
            request_id, session_id, prompt = pending_prompt
            if msg.get("id") == QUESTION_REQUEST_ID:
                pending_prompt = None
                finish(request_id, session_id, prompt,
                       extra_text="Got: " + json.dumps(msg.get("result"), sort_keys=True))
            elif msg.get("id") == PERMISSION_REQUEST_ID:
                # A rejected ask ends the prompt as cancelled (OpenCode 2.2.5).
                pending_prompt = None
                finish(request_id, session_id, prompt, stop_reason="cancelled")
            elif msg.get("id") == FS_REQUEST_ID:
                pending_prompt = None
                finish(request_id, session_id, prompt)
            continue

        if method == "initialize":
            time.sleep(float(sc.get("init_delay") or 0))
            log({"event": "initialized"})
            result(msg["id"], {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": True, "mcpCapabilities": {"http": True, "sse": False}},
                "agentInfo": {"name": "fake-opencode", "version": sc.get("agent_version") or "2.2.5"},
            })
        elif method == "session/new":
            counter += 1
            session_id = f"ses_new_{PID}_{counter}"
            sessions[session_id] = 0.0
            result(msg["id"], {"sessionId": session_id})
        elif method == "session/load":
            session_id = params.get("sessionId")
            if session_id not in (sc.get("known_sessions") or []):
                error(msg["id"], -32602, "session not found")
                continue
            # The whole conversation is replayed before the answer.
            text_chunk(session_id, "OLD REPLAY line one\n", message_id="msg_old")
            update(session_id, {"sessionUpdate": "usage_update", "used": 1, "size": 1000,
                                "cost": {"amount": 7.0, "currency": "USD"}})
            sessions[session_id] = 7.0
            result(msg["id"], {})
        elif method == "session/prompt":
            session_id = params.get("sessionId")
            prompt = dict(sc.get("prompt") or {})
            mode = prompt.get("mode", "text")
            if mode == "deny" and prompt.get("deny_times") is not None and denied >= int(prompt["deny_times"]):
                mode = "text"
            if mode == "deny":
                denied += 1
            if mode == "question":
                text_chunk(session_id, "Let me ask.\n")
                pending_prompt = (msg["id"], session_id, prompt)
                send({"jsonrpc": "2.0", "id": QUESTION_REQUEST_ID, "method": "elicitation/create", "params": {
                    "sessionId": session_id, "toolCallId": "call_q", "mode": "form",
                    "message": "Question",
                    "requestedSchema": {"type": "object", "properties": {
                        "q0": {"type": "string", "title": "Color", "description": "Which color?",
                               "oneOf": [{"const": "Red", "title": "Red"}, {"const": "Blue", "title": "Blue"}]},
                        "q0_custom": {"type": "string", "title": "Other"},
                    }},
                }})
            elif mode == "deny":
                pending_prompt = (msg["id"], session_id, prompt)
                send({"jsonrpc": "2.0", "id": PERMISSION_REQUEST_ID, "method": "session/request_permission", "params": {
                    "sessionId": session_id,
                    "toolCall": {"toolCallId": "call_p", "title": "shell"},
                    "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow"},
                                {"optionId": "reject", "kind": "reject_once", "name": "Reject"}],
                }})
            elif mode == "fs":
                pending_prompt = (msg["id"], session_id, prompt)
                send({"jsonrpc": "2.0", "id": FS_REQUEST_ID, "method": "fs/read_text_file",
                      "params": {"sessionId": session_id, "path": "/app/workspace/a.txt"}})
            elif mode == "hang":
                text_chunk(session_id, "Working on it\n")
                pending_prompt = (msg["id"], session_id, prompt)
            else:
                finish(msg["id"], session_id, prompt, extra_text=prompt.get("text", "Hello from fake") + "\n")
        elif method == "session/cancel":
            if pending_prompt is not None:
                request_id, session_id, prompt = pending_prompt
                pending_prompt = None
                finish(request_id, session_id, prompt, stop_reason="cancelled")
        elif method == "echo_inbound":
            # Asks the client something it does not serve; answers with what came back.
            send({"jsonrpc": "2.0", "id": FS_REQUEST_ID, "method": "fs/write_text_file",
                  "params": {"path": "/tmp/x", "content": "y"}})
            reprompt_waiting = msg["id"]
            for raw_reply in sys.stdin:
                reply = json.loads(raw_reply)
                log({"recv": reply})
                if reply.get("id") == FS_REQUEST_ID and "method" not in reply:
                    result(reprompt_waiting, {"client_answer": reply})
                    break
        elif method == "notify_then_answer":
            for i in range(3):
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"n": i}})
            result(msg["id"], {"ok": True})
        elif "id" in msg:
            error(msg["id"], -32601, f"Method not found: {method}")


if __name__ == "__main__":
    main()
