#!/usr/bin/env python3
"""NAME-acp.py: a llamakit server as an agent in your editor (Agent Client Protocol over stdin/stdout).

llamakit copies this into a server folder as <name>-acp.py (`new ... --acp`) and registers it in
~/.jetbrains/acp.json, so PyCharm (or another JetBrains IDE) can start it, one process per chat
connection. It sends the chat to this folder's llama-server and runs the tools the model asks for
through <name>-mcp.py, so permissions.json, the bubblewrap sandbox and the audit log all still apply.
The sandbox is the project that's open.

Approval happens in the editor's own dialog, never through the model:
  - looking at files in the project runs straight away
  - everything else (edits, commands, the web, reads outside the project) asks you first
  - anything permissions.json marks "ask" asks every time, even after "always allow"

It never starts the server: run `tkoc llama serve <server>` yourself first.

  ./NAME-acp.py              speak ACP (what the editor runs)
  ./NAME-acp.py --url URL    use another llama-server instead of config.json's host and port
"""
import argparse, http.client, json, os, socket, subprocess, sys, threading, urllib.parse, uuid

HERE = os.path.dirname(os.path.realpath(__file__))
SCRIPT = os.path.basename(__file__)
AGENT = SCRIPT[:-len("-acp.py")] if SCRIPT.endswith("-acp.py") else "agent"  # nova-acp.py runs nova-mcp.py
TOOLS = AGENT + "_"
PROG = os.environ.get("LLAMAKIT_PROG") or "tkoc llama"  # the registration sets it, so messages match what you type
MAX_STEPS = 40         # tool rounds in one reply
NEEDS_OK = "\n\n[This needs the user's approval. Show them the three lines above exactly"
NEEDS_OK_END = "If they say no, drop it.]"
DOWN = "{name}'s server isn't running. Start it in a terminal, then send that again:\n\n```\n{prog} serve {folder}\n```"
IN_EDITOR = """
YOU ARE INSIDE THE USER'S EDITOR
You are the user's personal assistant in their editor: explain code, find bugs, write and edit code, run things.
This section overrides anything above that disagrees with it.
- Your tools here are the {tools}* tools and, if listed, web_search and web_fetch. The server's own tools are not available.
- Your sandbox is the open project: {cwd}
- The editor shows the user an approval dialog by itself. Never write "Allow?" and wait; just make the call. If the result
  says the user said no, drop it and don't work around it.
- Refer to code as path:line. Make edits with {tools}edit_file instead of pasting whole files into the chat.
"""


def display_name():
    """The persona name permissions.json gives, else the agent's name."""
    try:
        with open(os.path.join(HERE, "permissions.json")) as f:
            name = (json.load(f).get("persona") or {}).get("name")
    except (OSError, ValueError, AttributeError):
        name = None
    return name or AGENT.capitalize()
KINDS = {"list_dir": "read", "read_file": "read", "write_file": "edit", "edit_file": "edit", "make_dir": "edit",
         "copy_path": "edit", "move_path": "move", "delete_path": "delete", "run_command": "execute",
         "search": "fetch", "fetch": "fetch"}

out_lock, reply_lock = threading.Lock(), threading.Lock()
waiting, sessions = {}, {}
next_id = 0


def send(message):
    with out_lock:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def ask_client(method, params):
    """Send the editor a request and wait for its answer ({} if it answered with an error)."""
    global next_id
    with reply_lock:
        next_id += 1
        key, slot = next_id, {"event": threading.Event(), "result": {}}
        waiting[key] = slot
    send({"id": key, "method": method, "params": params})
    slot["event"].wait()
    return slot["result"] or {}


class ToolServer:
    """One MCP server on a pipe: <name>-mcp.py or websearch.py."""

    def __init__(self, prefix, argv):
        self.prefix, self.argv, self.proc, self.n = prefix, argv, None, 0
        self.tools = {}

    def start(self):
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, env={**os.environ, "LLAMAKIT_CLIENT": "editor"})
        try:
            self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": SCRIPT.removesuffix(".py"), "version": "1"}})
            self.tools = {t["name"]: t for t in self.rpc("tools/list", {})["tools"]}
        except (OSError, ValueError):
            self.proc.kill()
            error = self.proc.stderr.read().strip()
            self.proc = None
            raise RuntimeError(error or f"{self.argv[-1]} didn't start")
        threading.Thread(target=self.proc.stderr.read, daemon=True).start()  # keep the pipe from filling

    def rpc(self, method, params):
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise ValueError("the tool server stopped")
        answer = json.loads(line)
        if "error" in answer:
            raise ValueError(answer["error"].get("message"))
        return answer["result"]

    def call(self, name, args):
        try:
            if self.proc is None or self.proc.poll() is not None:
                self.start()
            result = self.rpc("tools/call", {"name": name, "arguments": args})
            text = "\n".join(c.get("text", "") for c in result.get("content", []))
            return text, bool(result.get("isError"))
        except (OSError, ValueError, RuntimeError) as e:
            return f"[error] {e}", True

    def stop(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()


class Session:
    def __init__(self, cwd):
        self.id, self.cwd, self.root = uuid.uuid4().hex, os.path.realpath(cwd), os.path.realpath(cwd)
        self.cancelled, self.sock, self.always = threading.Event(), None, set()
        self.busy, self.problem = threading.Lock(), None
        self.servers = [ToolServer(TOOLS, [sys.executable, "-I", os.path.join(HERE, f"{AGENT}-mcp.py"), "-w", self.cwd])]
        if CONFIG.get("web_search"):
            self.servers.append(ToolServer("web_", [sys.executable, "-I", os.path.join(HERE, "websearch.py")]))
        for s in list(self.servers):
            try:
                s.start()
            except RuntimeError as e:
                self.servers.remove(s)
                self.problem = f"{s.prefix}* tools are off in this chat: {e}"
        try:
            with open(os.path.join(HERE, "persona.md")) as f:
                persona = f.read().strip() + "\n"
        except OSError:
            persona = ""
        self.messages = [{"role": "system", "content": persona + IN_EDITOR.format(cwd=self.cwd, tools=TOOLS)}]

    def update(self, event, **fields):
        send({"method": "session/update", "params": {"sessionId": self.id, "update": {"sessionUpdate": event, **fields}}})

    def say(self, text, kind="agent_message_chunk"):
        self.update(kind, content={"type": "text", "text": text})

    def tool_specs(self):
        specs = []
        for s in self.servers:
            for name, t in s.tools.items():
                schema = json.loads(json.dumps(t["inputSchema"]))
                schema.get("properties", {}).pop("approved", None)  # only the dialog can approve
                text = "\n".join(l for l in t["description"].splitlines() if not l.startswith('"ask" means'))
                specs.append({"type": "function", "function": {"name": s.prefix + name, "description": text, "parameters": schema}})
        return specs

    # ---------------- talking to llama-server ----------------
    def complete(self):
        """Stream one model turn into the chat. Returns (assistant message, finish reason)."""
        conn = http.client.HTTPConnection(HOST, PORT, timeout=900)
        conn.connect()
        self.sock = conn.sock
        body = {"model": CONFIG["alias"], "messages": self.messages, "stream": True}
        specs = self.tool_specs()
        if specs:
            body["tools"] = specs
        headers = {"Content-Type": "application/json"}
        if CONFIG.get("api_key"):
            headers["Authorization"] = "Bearer " + CONFIG["api_key"]
        text, calls, finish = "", {}, None
        try:
            conn.request("POST", BASE_PATH + "/v1/chat/completions", json.dumps(body), headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(response.read().decode(errors="replace")[:600])
            for raw in response:
                if self.cancelled.is_set():
                    break
                line = raw.decode(errors="replace").strip()
                if not line.startswith("data:") or line == "data: [DONE]":
                    continue
                chunk = json.loads(line[5:])
                if "error" in chunk:
                    raise RuntimeError(json.dumps(chunk["error"])[:600])
                for choice in chunk.get("choices", []):
                    delta = choice.get("delta") or {}
                    if delta.get("reasoning_content"):
                        self.say(delta["reasoning_content"], "agent_thought_chunk")
                    if delta.get("content"):
                        text += delta["content"]
                        self.say(delta["content"])
                    for part in delta.get("tool_calls") or []:
                        call = calls.setdefault(part.get("index", 0), {"id": "", "name": "", "arguments": ""})
                        fn = part.get("function") or {}
                        call["id"] = call["id"] or part.get("id") or ""
                        call["name"] += fn.get("name") or ""
                        call["arguments"] += fn.get("arguments") or ""
                    finish = choice.get("finish_reason") or finish
        finally:
            self.sock = None
            conn.close()
        message = {"role": "assistant", "content": text}
        if calls and finish != "length":  # a call cut off by the token limit isn't safe to run
            message["tool_calls"] = [{"id": c["id"] or uuid.uuid4().hex, "type": "function",
                                      "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                                     for _, c in sorted(calls.items())]
        return message, finish

    def shrink(self):
        """Drop the text of old tool results. True if that freed anything."""
        old = [m for m in self.messages if m["role"] == "tool"][:-4]
        big = [m for m in old if len(m["content"]) > 200]
        for m in big:
            m["content"] = "[old result dropped to save space; call the tool again if you need it]"
        return bool(big)

    # ---------------- tools ----------------
    def path(self, value):
        return os.path.realpath(os.path.join(self.root, os.path.expanduser(str(value))))

    def permission(self, card, key):
        """Ask in the editor's dialog. key None means there's no "always" choice."""
        options = [{"optionId": "once", "name": "Allow once", "kind": "allow_once"}]
        if key:
            options.append({"optionId": "always", "name": f"Always allow {key} in this chat", "kind": "allow_always"})
        options.append({"optionId": "no", "name": "Reject", "kind": "reject_once"})
        outcome = ask_client("session/request_permission",
                             {"sessionId": self.id, "toolCall": card, "options": options}).get("outcome") or {}
        choice = outcome.get("optionId") if outcome.get("outcome") == "selected" else None
        if choice == "always" and key:
            self.always.add(key)
        return choice in ("once", "always") and not self.cancelled.is_set()

    def run_tool(self, full_name, raw_args):
        server = next((s for s in self.servers if full_name.startswith(s.prefix) and full_name[len(s.prefix):] in s.tools), None)
        try:
            args = json.loads(raw_args)
        except ValueError:
            return "[error] the arguments weren't valid JSON"
        if server is None or not isinstance(args, dict):
            return f"[error] no tool named {full_name}" if server is None else "[error] the arguments must be an object"
        name = full_name[len(server.prefix):]
        args.pop("approved", None)
        reason = str(args.get("reason") or "")
        target = args.get("command") or args.get("path") or args.get("query") or args.get("url") or ""
        if args.get("source"):
            target = f"{args['source']} -> {args.get('destination')}"
        card = {"toolCallId": uuid.uuid4().hex, "title": f"{name}: {target}"[:400], "kind": KINDS.get(name, "other"),
                "status": "pending", "rawInput": args}
        # The whole request goes in the card, so nothing past the title's cut-off is approved unseen.
        content = [{"type": "content", "content": {"type": "text", "text": f"{target}\n\nWhy: {reason or '(no reason given)'}"}}]
        if "path" in args and server.prefix == TOOLS:
            path = self.path(args["path"])
            card["locations"] = [{"path": path}]
            if name == "edit_file":
                content.append({"type": "diff", "path": path, "oldText": str(args.get("old_text", "")),
                                "newText": str(args.get("new_text", ""))})
            elif name == "write_file":
                new = args.get("content", "")
                old = None
                if os.path.isfile(path):
                    with open(path, errors="replace") as f:
                        old = f.read()
                content.append({"type": "diff", "path": path, "oldText": old,
                                "newText": new if isinstance(new, str) else json.dumps(new, indent=2)})
        card["content"] = content
        self.update("tool_call", **card)
        hints = server.tools[name].get("annotations") or {}
        inside = "path" in args and os.path.commonpath([self.path(args["path"]), self.root]) == self.root
        free = hints.get("readOnlyHint") and not hints.get("openWorldHint") and inside
        ok = free or full_name in self.always or name == "set_workspace" or self.permission(card, full_name)
        if not ok:
            text, failed = "[the user said no to this call. Drop it.]", True
        else:
            self.update("tool_call_update", toolCallId=card["toolCallId"], status="in_progress")
            text, failed = server.call(name, dict(args))
            if server.prefix == TOOLS and NEEDS_OK in text and text.endswith(NEEDS_OK_END):
                if self.permission({**card, "title": "Permission rule: " + card["title"]}, None):
                    text, failed = server.call(name, {**args, "approved": True})
                else:
                    text, failed = "[the user said no to this call. Drop it.]", True
            if name == "set_workspace" and text.startswith("[ok]"):
                self.root = self.path(args["path"])
                self.always.clear()  # "always" was for the old folder
        shown = [c for c in content if c["type"] == "diff"] + [{"type": "content", "content": {"type": "text", "text": text}}]
        self.update("tool_call_update", toolCallId=card["toolCallId"], status="failed" if failed else "completed", content=shown)
        return text

    # ---------------- one prompt ----------------
    def user_message(self, blocks):
        parts, images = [], []
        for b in blocks:
            kind = b.get("type")
            if kind == "text":
                parts.append(b["text"])
            elif kind == "image":
                images.append({"type": "image_url", "image_url": {"url": f"data:{b['mimeType']};base64,{b['data']}"}})
            elif kind == "resource_link":
                parts.append(f"[attached: {urllib.parse.unquote(b['uri'].removeprefix('file://'))}]")
            elif kind == "resource":
                r = b.get("resource") or {}
                parts.append(f"[attached: {urllib.parse.unquote(str(r.get('uri', '')).removeprefix('file://'))}]\n"
                             f"```\n{r.get('text', '(not text)')}\n```")
        text = "\n".join(parts)
        return {"role": "user", "content": [{"type": "text", "text": text}, *images] if images else text}

    def prompt(self, blocks):
        self.cancelled.clear()
        if self.problem:
            self.say(f"_{self.problem}_\n\n")
            self.problem = None
        self.messages.append(self.user_message(blocks))
        for _ in range(MAX_STEPS):
            try:
                message, finish = self.complete()
            except (OSError, http.client.HTTPException, RuntimeError, ValueError, AttributeError) as e:
                if self.cancelled.is_set():
                    return "cancelled"
                if isinstance(e, ConnectionRefusedError):
                    self.messages.pop()
                    self.say(DOWN.format(name=NAME, prog=PROG, folder=os.path.basename(HERE)))
                    return "end_turn"
                if "context" in str(e).lower() and self.shrink():
                    continue
                self.say(f"\n\n{NAME}'s server answered with an error: {e}\n\nIf the chat is too long, start a new one.")
                return "end_turn"
            if self.cancelled.is_set():
                if message["content"]:
                    self.messages.append({"role": "assistant", "content": message["content"]})
                return "cancelled"
            self.messages.append(message)
            if not message.get("tool_calls"):
                return "max_tokens" if finish == "length" else "end_turn"
            for call in message["tool_calls"]:
                text = ("[cancelled by the user]" if self.cancelled.is_set()
                        else self.run_tool(call["function"]["name"], call["function"]["arguments"]))
                self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
            if self.cancelled.is_set():
                return "cancelled"
        return "max_turn_requests"

    def cancel(self):
        self.cancelled.set()
        sock = self.sock
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for s in self.servers:  # ends a running command; the next call starts it again in the project
            s.stop()
        self.root = self.cwd


def handle(method, params):
    if method == "initialize":
        return {"protocolVersion": 1, "authMethods": [],
                "agentInfo": {"name": AGENT, "title": NAME, "version": "1.1.0"},
                "agentCapabilities": {"loadSession": False,
                                      "promptCapabilities": {"image": bool(CONFIG.get("mmproj")), "embeddedContext": True}}}
    if method == "session/new":
        s = Session(params["cwd"])
        sessions[s.id] = s
        return {"sessionId": s.id}
    if method == "session/prompt":
        s = sessions[params["sessionId"]]
        with s.busy:
            return {"stopReason": s.prompt(params["prompt"])}
    if method == "authenticate":
        return {}
    raise NotImplementedError(method)


def answer(message):
    try:
        send({"id": message["id"], "result": handle(message["method"], message.get("params") or {})})
    except NotImplementedError as e:
        send({"id": message["id"], "error": {"code": -32601, "message": f"method not found: {e}"}})
    except Exception as e:
        send({"id": message["id"], "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}})


def main():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if "method" not in message:
            slot = waiting.pop(message.get("id"), None)
            if slot:
                slot["result"] = message.get("result")
                slot["event"].set()
        elif "id" in message:
            threading.Thread(target=answer, args=(message,), daemon=True).start()
        elif message["method"] == "session/cancel":
            s = sessions.get((message.get("params") or {}).get("sessionId"))
            if s:
                s.cancel()
    for s in sessions.values():
        s.cancel()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="A llamakit server as an ACP agent for your editor (see the docstring).")
    ap.add_argument("--url", help="llama-server address (default: config.json's host and port)")
    cli = ap.parse_args()
    with open(os.path.join(HERE, "config.json")) as f:
        CONFIG = json.load(f)
    host = CONFIG.get("host") or "127.0.0.1"
    url = urllib.parse.urlsplit(cli.url or f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{CONFIG['port']}")
    HOST, PORT, BASE_PATH = url.hostname, url.port or 80, url.path.rstrip("/")
    NAME = display_name()
    main()
