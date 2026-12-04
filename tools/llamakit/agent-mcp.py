#!/usr/bin/env python3
"""NAME-mcp.py: a llamakit server's own tools, as an MCP server for llama-server's web page.

llamakit copies this into a server folder as <name>-mcp.py (`new ... --mcp`), and the file name
is the tools' prefix: nova-mcp.py gives nova_list_dir, nova_read_file, nova_write_file,
nova_edit_file, nova_make_dir, nova_move_path, nova_copy_path, nova_delete_path,
nova_run_command and nova_set_workspace. llama-server starts it from mcp.json.

Every call is checked against permissions.json and logged to its audit log, unless config.json
next to this file says "no_logging": true. The policy format is the Ollama runner's
(ollama/personas/PERSONA-FORMAT.md): tools, rules, first match wins. What an effect means here:

  allow  runs (the web page may still ask you first; that's the page's own setting)
  ask    the model must ask you in the chat first. The call runs only when it repeats it with
         approved: true, after you said yes
  deny   refused, and the model tells you which rule refused it

Commands run in bubblewrap: the whole filesystem read-only except the sandbox. The file tools
can only change things inside the sandbox, whatever the rules say.

  ./NAME-mcp.py --check                  validate permissions.json; show the tools the model gets
  ./NAME-mcp.py [permissions.json]       speak MCP on stdin/stdout (what llama-server runs)
  ./NAME-mcp.py -w DIR ...               use DIR as the sandbox instead of workspace.root

Changes to permissions.json take effect when the server restarts: tkoc llama serve <server>
"""
import argparse, datetime, json, os, re, shutil, subprocess, sys

VERSION = "1.1.0"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")  # newest first
HERE = os.path.dirname(os.path.realpath(__file__))
SCRIPT = os.path.basename(__file__)
OWN_NAME = SCRIPT[:-len("-mcp.py")] if SCRIPT.endswith("-mcp.py") else "agent"

_ap = argparse.ArgumentParser(description="A llamakit server's own tools as an MCP server (see the docstring).")
_ap.add_argument("config", nargs="?", default=os.path.join(HERE, "permissions.json"),
                 help="permissions file (default: permissions.json next to this file)")
_ap.add_argument("--check", action="store_true", help="validate the file and print the tools the model gets")
_ap.add_argument("-w", "--workspace", metavar="DIR", help="sandbox folder instead of workspace.root")
_ap.add_argument("--name", default=OWN_NAME,
                 help=f"this server's name in mcp.json; llama-server shows tools as <name>_<tool> (default: {OWN_NAME})")
ARGS = _ap.parse_args()
CONFIG_PATH = os.path.realpath(ARGS.config)
PREFIX = ARGS.name + "_"


def fail(msg):
    sys.exit(f"{SCRIPT}: {CONFIG_PATH}: {msg}")  # llama-server logs this as the server's stderr


try:
    with open(CONFIG_PATH) as f:
        CONFIG = json.load(f)
except (OSError, ValueError) as e:
    fail(e)


def no_logging():
    """True when the server folder's config.json turns logging off: then nothing goes to the audit log."""
    try:
        with open(os.path.join(HERE, "config.json")) as f:
            return bool(json.load(f).get("no_logging"))
    except (OSError, ValueError, AttributeError):
        return False


PERSONA, WS = CONFIG.get("persona", {}), CONFIG.get("workspace", {})
POLICY, LIMITS = CONFIG.get("policy", {}), CONFIG.get("limits", {})
NAME = PERSONA.get("name") or CONFIG.get("displayName") or ARGS.name.capitalize()
EFFECTS = ("allow", "ask", "deny")
AUDIT = CONFIG.get("audit", {}).get("logFile")
if AUDIT:
    AUDIT = os.path.realpath(os.path.join(os.path.dirname(CONFIG_PATH), os.path.expanduser(AUDIT)))
AUDIT_OFF = bool(AUDIT) and no_logging()

# The sandbox may never contain these, or the model could rewrite its own rules or its log.
PROTECTED = [("the permissions file's folder", os.path.dirname(CONFIG_PATH)),
             (f"{SCRIPT}'s folder", HERE)] + ([("the audit log", AUDIT)] if AUDIT else [])


def workspace_problem(root):
    """Why root (a real path) can't be the sandbox, or None if it can."""
    if not os.path.isdir(root):
        return f"{root} is not a folder"
    for what, path in PROTECTED:
        if os.path.commonpath([path, root]) == root:
            return (f"{root} contains {what} ({path}), which must stay outside the sandbox "
                    "so the model can't change its own rules")
    return None


if not WS.get("root"):
    fail("workspace.root is required")
ROOT = os.path.realpath(os.path.expanduser(ARGS.workspace or WS["root"]))
_problem = workspace_problem(ROOT)
if _problem:
    fail(("--workspace: " if ARGS.workspace else "workspace.root: ") + _problem)
SANDBOX_REQUIRED = WS.get("sandbox", True)
BWRAP = shutil.which("bwrap") if SANDBOX_REQUIRED else None
HIDE_HOME = bool(WS.get("hideHome", False))
TIMEOUT = LIMITS.get("timeoutMs", 30000) / 1000
MAX_OUT = LIMITS.get("maxOutputChars", 8000)
DEFAULT = POLICY.get("default", "ask")
DENY_CONTAINS = POLICY.get("denyCommandsContaining", [])
if DEFAULT not in EFFECTS:
    fail("policy.default must be allow, ask or deny")
if not isinstance(DENY_CONTAINS, list) or not all(isinstance(s, str) and s for s in DENY_CONTAINS):
    fail("policy.denyCommandsContaining must be a list of non-empty strings")


def resolve(path):
    """Real location of a path: relative to the sandbox, with ~, .. and symlinks resolved."""
    return os.path.realpath(os.path.join(ROOT, os.path.expanduser(str(path))))


def in_sandbox(path):
    return os.path.commonpath([resolve(path), ROOT]) == ROOT


# ---------------- tools ----------------
PATH_ARG = {"type": "string", "description": "Absolute path, ~/..., or relative to the sandbox"}
COMMON_ARGS = {
    "reason": {"type": "string", "description": "One short sentence: why you are making this call"},
    "approved": {"type": "boolean", "description": "Leave this out. Set it to true only to repeat a call "
                 "that answered it needs approval, after the user said yes in the chat"},
}
# name: (description, arguments, required, MCP annotations)
BASE = {
    "list_dir": ("List the entries of a folder (d = folder, - = file).",
                 {"path": PATH_ARG}, ["path"], {"readOnlyHint": True}),
    "read_file": ("Read a text file. For long files, read part of it with start_line and line_count.",
                  {"path": PATH_ARG,
                   "start_line": {"type": "integer", "description": "First line to return, counting from 1"},
                   "line_count": {"type": "integer", "description": "How many lines to return"}},
                  ["path"], {"readOnlyHint": True}),
    "write_file": ("Create a file, or replace a file's entire contents, inside the sandbox. Missing parent "
                   "folders are created. To change part of a file, use {p}edit_file instead.",
                   {"path": PATH_ARG,
                    "content": {"type": "string", "description": "The complete new file contents"}},
                   ["path", "content"], {"readOnlyHint": False, "destructiveHint": True}),
    "edit_file": ("Change part of a file inside the sandbox: replace one exact piece of text with new text. "
                  "old_text must appear exactly once in the file, so include enough surrounding lines.",
                  {"path": PATH_ARG,
                   "old_text": {"type": "string", "description": "The exact text to replace"},
                   "new_text": {"type": "string", "description": "The text to put in its place"}},
                  ["path", "old_text", "new_text"], {"readOnlyHint": False, "destructiveHint": True}),
    "make_dir": ("Create a folder, and any missing parent folders, inside the sandbox.",
                 {"path": PATH_ARG}, ["path"], {"readOnlyHint": False, "destructiveHint": False}),
    "move_path": ("Move or rename a file or folder inside the sandbox. If destination is an existing "
                  "folder, the item goes inside it.",
                  {"source": PATH_ARG, "destination": PATH_ARG}, ["source", "destination"],
                  {"readOnlyHint": False, "destructiveHint": True}),
    "copy_path": ("Copy a file or folder inside the sandbox. If destination is an existing folder, the copy "
                  "goes inside it.",
                  {"source": PATH_ARG, "destination": PATH_ARG}, ["source", "destination"],
                  {"readOnlyHint": False, "destructiveHint": True}),
    "delete_path": ("Delete a file, or a folder and everything in it, inside the sandbox.",
                    {"path": PATH_ARG}, ["path"], {"readOnlyHint": False, "destructiveHint": True}),
    "run_command": ("Run one bash command line, with the sandbox as the working directory.",
                    {"command": {"type": "string", "description": "The exact command line"}},
                    ["command"], {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True}),
    "set_workspace": ("Move your sandbox to another existing folder. Use it only when the user tells you to "
                      "work in that folder; it always needs their approval. Afterwards commands run there, "
                      "relative paths start there, and file changes are limited to it.",
                      {"path": {"type": "string", "description": "The folder to work in: absolute, ~/..., "
                                "or relative to the current sandbox"}},
                      ["path"], {"readOnlyHint": False, "destructiveHint": False}),
}
WRITE_TOOLS = ("write_file", "edit_file", "make_dir", "move_path", "copy_path", "delete_path")
PATH_KEYS = ("path", "source", "destination")
ENABLED = CONFIG.get("tools", [])
if not isinstance(ENABLED, list) or set(ENABLED) - set(BASE):
    fail(f"tools must be a list drawn from {sorted(BASE)}")

# ---------------- policy rules ----------------
RULE_KEYS = {"tool", "effect", "note", "timeoutMs"}  # every other key in a rule is an argument pattern


def compile_rules():
    rules = []
    for n, r in enumerate(POLICY.get("rules", []), 1):
        where = f"policy.rules #{n}"
        names = r.get("tool") if isinstance(r.get("tool"), list) else [r.get("tool")]
        if not names or not all(x in BASE for x in names):
            fail(f"{where}: unknown tool {r.get('tool')!r}")
        if "set_workspace" in names:
            fail(f"{where}: set_workspace always asks you; policy rules can't change that")
        if r.get("effect") not in EFFECTS:
            fail(f"{where}: effect must be allow, ask or deny")
        pats = {k: str(v) for k, v in r.items() if k not in RULE_KEYS and not k.startswith("_")}
        conds = {}
        for k, v in pats.items():
            try:
                conds[k] = re.compile(v.replace("{{root}}", re.escape(ROOT)))
            except re.error as e:
                fail(f"{where}: bad {k} pattern: {e}")
        rules.append({"n": n, "tools": names, "effect": r["effect"], "conds": conds, "pats": pats,
                      "note": r.get("note", ""), "timeout": r.get("timeoutMs")})
    return rules


RULES = compile_rules()


def decide(name, args):
    """(effect, why, timeout seconds) for one call. Rewrites path arguments to their real paths."""
    if name not in ENABLED:
        return "deny", "tool not enabled in permissions.json", TIMEOUT
    for key in PATH_KEYS:
        if key in args:
            args[key] = resolve(args[key])  # judge the real location, and act on exactly that path
            if name in WRITE_TOOLS and not in_sandbox(args[key]):
                return "deny", "built-in rule: file changes stay inside the sandbox", TIMEOUT
    if name in ("move_path", "delete_path") and args.get("source", args.get("path")) == ROOT:
        return "deny", "built-in rule: the sandbox folder itself can't be moved or deleted", TIMEOUT
    if name == "set_workspace":  # built in: rules and the default never apply
        if "path" not in args:
            return "deny", "set_workspace needs a path", TIMEOUT
        problem = workspace_problem(args["path"])
        if problem:
            return "deny", f"built-in rule: {problem}", TIMEOUT
        if args["path"] == ROOT:
            return "allow", "already the sandbox", TIMEOUT
        return "ask", "built-in rule: moving the sandbox always asks", TIMEOUT
    if name == "run_command":
        cmd = str(args.get("command", ""))
        if SANDBOX_REQUIRED and not BWRAP:
            return "deny", "built-in rule: sandbox required but bwrap is not installed", TIMEOUT
        hit = next((s for s in DENY_CONTAINS if s in cmd), None)
        if hit is not None:
            return "deny", f"command contains {json.dumps(hit)}", TIMEOUT
    for r in RULES:
        if name in r["tools"] and all(rx.search(str(args.get(k, ""))) for k, rx in r["conds"].items()):
            why = f"rule #{r['n']}" + (f": {r['note']}" if r["note"] else "")
            return r["effect"], why, (r["timeout"] / 1000 if r["timeout"] else TIMEOUT)
    return DEFAULT, "no rule matched (policy default)", TIMEOUT


# ---------------- what the model sees: tool definitions with their rules ----------------
def tool_definitions():
    """MCP tool list. Each description carries the rules that apply to it, so what the model is
    told always matches what is enforced. Paths are given as "the sandbox", which stays true
    after set_workspace (llama-server reads this list once, at startup)."""
    defs = []
    for name in ENABLED:
        desc, props, required, hints = BASE[name]
        lines = [desc.replace("{p}", PREFIX)]
        if name == "run_command":
            lines.append("Runs in a sandbox: it can change files inside the sandbox and nothing outside it"
                         + ("; other home folders are hidden" if HIDE_HOME else "") + ". /tmp is a throwaway."
                         if BWRAP else "Not sandboxed: commands run with the user's full access.")
            if DENY_CONTAINS:
                lines.append("Always denied, any command containing: " + " ".join(json.dumps(s) for s in DENY_CONTAINS))
        if name != "set_workspace":
            mine = [r for r in RULES if name in r["tools"]]
            if mine:
                lines.append("Permissions, checked top to bottom, first match wins:")
                for r in mine:
                    what = r["note"] or ", ".join(f"{k} ~ {v}" for k, v in r["pats"].items()) or "any call"
                    lines.append(f"- {r['effect']}: {what}")
            lines.append(f"- {DEFAULT}: anything else")
        lines.append('"ask" means: the result tells you to get the user\'s yes in the chat, then repeat the '
                     'call with approved: true. "deny" is final.')
        defs.append({"name": name, "description": "\n".join(lines),
                     "inputSchema": {"type": "object", "properties": {**props, **COMMON_ARGS}, "required": required},
                     "annotations": {"title": f"{NAME}: {name.replace('_', ' ')}", "openWorldHint": False, **hints}})
    return defs


# ---------------- running tools ----------------
def sandbox_args():
    """bubblewrap arguments: the whole filesystem read-only, except the sandbox."""
    a = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
         "--tmpfs", "/tmp",   # throwaway scratch space
         "--tmpfs", "/run"]   # hides control sockets (Docker, systemd/D-Bus, ssh-agent) that act outside
    resolv = os.path.dirname(os.path.realpath("/etc/resolv.conf"))
    if resolv.startswith("/run/") and os.path.isdir(resolv):
        a += ["--ro-bind", resolv, resolv]  # but keep DNS working
    if HIDE_HOME:
        a += ["--tmpfs", "/home"]
    a += ["--bind", ROOT, ROOT]
    if HIDE_HOME:
        a += ["--setenv", "HOME", ROOT]
    return a + ["--chdir", ROOT, "--die-with-parent"]


def execute(name, args, timeout):
    global ROOT, RULES  # set_workspace moves the sandbox
    try:
        if name == "list_dir":
            base = args["path"]
            return "\n".join(("d " if os.path.isdir(os.path.join(base, e)) else "- ") + e
                             for e in sorted(os.listdir(base))) or "(empty)"
        if name == "read_file":
            with open(args["path"], errors="replace") as f:
                lines = f.read().splitlines(keepends=True)
            start = max(int(args.get("start_line") or 1), 1)
            count = int(args["line_count"]) if args.get("line_count") else len(lines)
            part = lines[start - 1:start - 1 + count]
            head = (f"[lines {start}-{start + len(part) - 1} of {len(lines)}]\n"
                    if start > 1 or count < len(lines) else "")
            return (head + "".join(part)) or "(empty file)"
        if name in WRITE_TOOLS:  # second check; decide() already refused these
            paths = [resolve(args[k]) for k in PATH_KEYS if k in args]
            if not all(in_sandbox(p) for p in paths):
                return "[error] refusing to change anything outside the sandbox"
        if name == "write_file":
            path, content = paths[0], args["content"]
            if not isinstance(content, str):  # models sometimes pass JSON as an object
                content = json.dumps(content, indent=2)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(content)
            return f"[ok] wrote {len(content)} chars to {path}"
        if name == "edit_file":
            path, old, new = paths[0], str(args["old_text"]), str(args["new_text"])
            with open(path, errors="replace") as f:
                text = f.read()
            found = text.count(old) if old else 0
            if found != 1:
                return (f"[error] old_text appears {found} times in {path}; it must appear exactly once. "
                        "Include more surrounding text, or read the file first.")
            with open(path, "w") as f:
                f.write(text.replace(old, new, 1))
            return f"[ok] edited {path}"
        if name == "make_dir":
            os.makedirs(paths[0], exist_ok=True)
            return f"[ok] folder {paths[0]} exists"
        if name in ("move_path", "copy_path"):
            src, dst = resolve(args["source"]), resolve(args["destination"])
            if os.path.isdir(dst):
                dst = os.path.join(dst, os.path.basename(src))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if name == "move_path":
                shutil.move(src, dst)
            elif os.path.isdir(src):
                shutil.copytree(src, dst, symlinks=True)  # copy links as links, never what they point at
            else:
                shutil.copy2(src, dst)
            return f"[ok] {'moved' if name == 'move_path' else 'copied'} {src} -> {dst}"
        if name == "delete_path":
            path = paths[0]
            if path == ROOT:
                return "[error] the sandbox folder itself can't be deleted"
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            return f"[ok] deleted {path}"
        if name == "run_command":
            cmd = ["/bin/bash", "-c", str(args["command"])]
            if BWRAP:
                cmd = [BWRAP, *sandbox_args(), *cmd]
            elif SANDBOX_REQUIRED:
                return "[error] sandbox required but bwrap is not installed"
            r = subprocess.run(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               errors="replace", timeout=timeout)
            out = r.stdout + (("\n[stderr]\n" + r.stderr) if r.stderr.strip() else "")
            return f"[exit {r.returncode}]\n{out}".strip()
        if name == "set_workspace":
            old = ROOT
            if args["path"] == old:
                return f"[ok] you are already working in {old}"
            ROOT = args["path"]
            RULES = compile_rules()  # {{root}} in the rules follows the sandbox
            return (f"[ok] your sandbox is now {ROOT} (was {old}). Commands run there, relative paths start "
                    "there, and file changes are limited to it.")
        return f"[error] unknown tool {name}"
    except subprocess.TimeoutExpired:
        return f"[timeout after {timeout:g}s]"
    except Exception as e:
        return f"[error] {e}"


def clip(text):
    if len(text) <= MAX_OUT:
        return text, False
    return (text[:MAX_OUT] + f"\n[output truncated: {len(text) - MAX_OUT} more chars. Narrow it down, "
            f"for example with {PREFIX}read_file start_line and line_count.]"), True


def describe(name, args):
    """One-line, human-readable version of a call."""
    if name == "run_command":
        return str(args.get("command", ""))
    if name == "write_file":
        return f"write {len(str(args.get('content', '')))} chars to {args.get('path')}"
    if name == "edit_file":
        return f"edit {args.get('path')}"
    if name == "make_dir":
        return f"create folder {args.get('path')}"
    if name in ("move_path", "copy_path"):
        return f"{name.split('_')[0]} {args.get('source')} -> {args.get('destination')}"
    if name == "delete_path":
        return f"delete {args.get('path')}"
    if name == "set_workspace":
        return f"work in {args.get('path')} instead of {ROOT}"
    if name == "read_file" and (args.get("start_line") or args.get("line_count")):
        return (f"read {args.get('path')} (from line {args.get('start_line') or 1}, "
                f"{args.get('line_count') or 'all'} lines)")
    verb = {"list_dir": "list", "read_file": "read"}.get(name, name)
    return f"{verb} {args.get('path', '')}"


def fill(template, **values):
    for k, v in values.items():
        template = template.replace("{{" + k + "}}", str(v))
    return template


def audit(**entry):
    if not AUDIT or AUDIT_OFF:
        return
    entry = {"time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
             "persona": CONFIG.get("id"), "policyVersion": POLICY.get("version"),
             "client": os.environ.get("LLAMAKIT_CLIENT", "llama-server"), "workspace": ROOT, **entry}
    try:
        fd = os.open(AUDIT, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)  # it records what you asked for
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        print(f"{SCRIPT}: audit log write failed: {e}", file=sys.stderr, flush=True)


MESSAGES = CONFIG.get("messages", {})
ASK_MSG = MESSAGES.get("ask", "{{name}} wants to: {{action}}\nWhy: {{reason}}\nAllow?")
DENY_MSG = MESSAGES.get("deny", "Not allowed by policy ({{why}}): {{action}}")
# Calls that answered "needs approval", by exact tool + arguments. approved: true is accepted only
# for one of these, so the model can't skip straight to approved: true on a first call.
PENDING, MAX_PENDING = [], 50


def call_key(name, args):
    return json.dumps([name, args], sort_keys=True, default=str)


def call_tool(name, arguments):
    """Decide on, maybe run, and log one call. Returns an MCP tools/call result."""
    if name not in BASE:
        return {"content": [{"type": "text", "text": f"no tool named {name!r}"}], "isError": True}
    args = dict(arguments) if isinstance(arguments, dict) else {}
    reason = str(args.pop("reason", "") or "").strip()
    approved = args.pop("approved", False) in (True, "true", "True", "yes")
    effect, why, timeout = decide(name, args)
    action = describe(name, args)
    vals = dict(name=NAME, action=action, command=action, reason=reason or "(no reason given)", why=why)
    key = call_key(name, args)
    if effect == "ask" and not (approved and key in PENDING):
        if key not in PENDING:
            PENDING.append(key)
            del PENDING[:-MAX_PENDING]
        text = (fill(ASK_MSG, **vals) + "\n\n[This needs the user's approval. Show them the three lines above "
                "exactly, then stop and wait. If they say yes, repeat this exact call with approved: true. "
                "If they say no, drop it.]")
        audit(tool=name, action=action, reason=reason, effect=effect, matched=why, decision="asked",
              resultChars=len(text), truncated=False)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    if effect == "deny":
        text = fill(DENY_MSG, **vals) + "\n\n[Final: don't retry this or work around it. Tell the user.]"
        audit(tool=name, action=action, reason=reason, effect=effect, matched=why, decision="deny",
              resultChars=len(text), truncated=False)
        return {"content": [{"type": "text", "text": text}], "isError": True}
    decision = "approved-in-chat" if effect == "ask" else "allow"
    if effect == "ask":
        PENDING.remove(key)
    text, cut = clip(execute(name, args, timeout))
    audit(tool=name, action=action, reason=reason, effect=effect, matched=why, decision=decision,
          resultChars=len(text), truncated=cut)
    return {"content": [{"type": "text", "text": text}], "isError": text.startswith(("[error]", "[timeout"))}


# ---------------- MCP over stdio ----------------
def handle(message):
    """The reply to one JSON-RPC message, or None for a notification."""
    method, msg_id, params = message.get("method"), message.get("id"), message.get("params") or {}
    if msg_id is None:
        return None  # notifications: initialized, cancelled, ...
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": SCRIPT.removesuffix(".py"), "version": VERSION},
                  "instructions": f"{NAME}'s sandboxed, policy-checked file and shell tools. Sandbox: {ROOT}."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tool_definitions()}
    elif method == "tools/call":
        result = call_tool(params.get("name"), params.get("arguments") or {})
    else:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve_stdio():
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            batch = message if isinstance(message, list) else [message]
            replies = [r for r in (handle(m) for m in batch if isinstance(m, dict)) if r]
            reply = replies if isinstance(message, list) else (replies[0] if replies else None)
        if reply:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    if ARGS.check:
        print(f"OK: {CONFIG_PATH}\ntools {[PREFIX + n for n in ENABLED]}\n{len(RULES)} rules, default {DEFAULT}, "
              f"sandbox {ROOT} ({'bwrap' if BWRAP else 'NOT confined' if not SANDBOX_REQUIRED else 'bwrap MISSING'})"
              + (f", audit log off (no_logging in config.json)" if AUDIT_OFF else f", audit log {AUDIT}" if AUDIT
                 else ""))
        for d in tool_definitions():
            print(f"\n--- {PREFIX}{d['name']} ---\n{d['description']}")
    else:
        serve_stdio()
