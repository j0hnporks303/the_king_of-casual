#!/usr/bin/env python3
"""Run llama-server for this folder's model with config.json and persona.md.

  ./serve.py             run the server in the foreground (Ctrl-C stops it)
  ./serve.py --dry-run   show which llama-server and device it would use, and the full command

Normally `tkoc llama serve <name>` (or `llamakit serve <name>`) runs this in the background through systemd.

With "web_search": true in config.json, llama-server also runs websearch.py from this folder, which
gives the model web_search (DuckDuckGo) and web_fetch (read a public web page) in the web page's chat.
With "mcp": true it also runs the servers in mcp.json: the model's own sandboxed tools (<agent>-mcp.py,
checked against permissions.json), only while the server is local or has an API key.
With "no_logging": true under systemd, llama-server's start-up reaches the journal (so a model that won't
load says why) and nothing after it does; in a terminal it shows everything and keeps nothing.

With "llama_server": "auto" (the default) it checks every llama-server on this machine,
including the one Ollama ships, and runs the first one that can use a GPU.
LLAMA_SERVER=/path/to/llama-server overrides that for one run.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "chat-template.jinja"   # the model's chat template plus the lines that apply persona.md
WEBSEARCH = HERE / "websearch.py"         # the MCP server behind web_search and web_fetch
MCP_JSON = HERE / "mcp.json"              # the model's own tools (<agent>-mcp.py), with "mcp": true
LOOPBACK = ("127.0.0.1", "localhost", "::1")
WRITES_CHATS = ("--log-file", "--log-prompts-dir", "--slot-save-path")  # refused while no_logging is on
READY = re.compile(rb"listening on https?://")  # llama-server has loaded the model and takes requests
# Flags that give the server tools beyond the two web ones: --allow-unauthenticated-tools would open them too.
SERVER_TOOLS = ("--mcp-servers-config", "--mcp-servers-json", "--tools", "--ui-mcp-proxy", "--webui-mcp-proxy",
                "--agent", "-ag", "--ui-mcp-proxy-allow-private-urls")
SAMPLING_FLAGS = {
    "temperature": "--temp",
    "top_p": "--top-p",
    "top_k": "--top-k",
    "min_p": "--min-p",
    "repeat_penalty": "--repeat-penalty",
    "presence_penalty": "--presence-penalty",
}


def die(message: str):
    sys.exit(f"serve.py: {message}")


def warn(message: str):
    print(f"serve.py: {message}", file=sys.stderr)


def gpu_devices(binary: str, env: dict) -> list[str] | None:
    """The GPU devices this llama-server build can use ([] = CPU only), or None if it won't run."""
    try:
        result = subprocess.run([binary, "--list-devices"], env=env, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = result.stdout + result.stderr
    if "Available devices:" not in output:
        return None
    listing = output.split("Available devices:", 1)[1]
    return [line.strip() for line in listing.splitlines() if re.match(r"\s+\S+: ", line)]


def candidates() -> list[tuple[str, dict]]:
    """(binary, extra environment) for each llama-server build here, in the order to try them."""
    found, seen = [], set()

    def add(binary: str, extra: dict | None = None):
        extra = extra or {}
        key = (os.path.realpath(binary), tuple(sorted(extra.items())))
        if os.path.isfile(binary) and os.access(binary, os.X_OK) and key not in seen:
            seen.add(key)
            found.append((binary, extra))

    dirs = os.environ.get("PATH", "").split(os.pathsep) + [str(Path.home() / ".local/bin"), "/usr/local/bin", "/usr/bin"]
    for d in dirs:
        if d:
            add(os.path.join(d, "llama-server"))
    # Ollama ships its own llama-server. Its GPU backends sit in subfolders and only load when asked for.
    for root in ("/usr/local/lib/ollama", "/usr/lib/ollama", str(Path.home() / ".local/lib/ollama")):
        newest_first = lambda p: [int(n) for n in re.findall(r"\d+", Path(p).parent.name)]  # noqa: E731
        backends = sorted(glob.glob(f"{root}/cuda_v*/libggml-cuda.so"), key=newest_first, reverse=True)
        backends += glob.glob(f"{root}/vulkan/libggml-vulkan.so") + glob.glob(f"{root}/rocm*/libggml-hip.so")
        for lib in backends:
            add(os.path.join(root, "llama-server"), {"GGML_BACKEND_PATH": lib})
        add(os.path.join(root, "llama-server"))
    return found


def pick_server(cfg: dict) -> tuple[str, dict, list[str]]:
    """(binary, extra environment, GPU devices) to run."""
    user_env = cfg.get("env") or {}
    wanted = os.environ.get("LLAMA_SERVER") or cfg.get("llama_server") or "auto"
    if wanted != "auto":
        binary = shutil.which(wanted) or wanted
        devices = gpu_devices(binary, {**os.environ, **user_env})
        if devices is None:
            die(f"can't run {wanted}")
        return binary, {}, devices
    fallback = None
    for binary, extra in candidates():
        devices = gpu_devices(binary, {**os.environ, **extra, **user_env})
        if devices:
            return binary, extra, devices
        if devices == [] and fallback is None:
            fallback = (binary, extra, [])
    if fallback:
        return fallback
    die('no llama-server found. Install one with `tkoc llama update`, or set "llama_server" in config.json')


def persona() -> str:
    path = HERE / "persona.md"
    return path.read_text().strip() if path.exists() else ""


def build_args(cfg: dict, help_text: str) -> list[str]:
    def supported(flag: str) -> bool:
        if flag in help_text:
            return True
        warn(f"this llama-server has no {flag}, so that setting is skipped")
        return False

    args = []
    if cfg.get("model"):
        if not os.path.exists(cfg["model"]):
            die(f"the model file is gone: {cfg['model']}\n"
                "  If it was an Ollama model you removed, pull it again and rebuild this folder:\n"
                "  tkoc llama new <model> -o <this folder> --force")
        args += ["--model", cfg["model"]]
    elif cfg.get("hf_repo"):
        args += ["--hf-repo", cfg["hf_repo"]]
    else:
        die('config.json needs "model" (a .gguf file) or "hf_repo"')
    if cfg.get("mmproj"):
        if not os.path.exists(cfg["mmproj"]):
            die(f"the vision projector file is gone: {cfg['mmproj']} (set \"mmproj\" to null to run without it)")
        args += ["--mmproj", cfg["mmproj"]]
    args += ["--alias", cfg["alias"], "--host", cfg.get("host") or "127.0.0.1", "--port", str(cfg["port"])]
    for key, flag in (("ctx_size", "--ctx-size"), ("gpu_layers", "--n-gpu-layers")):
        if cfg.get(key) not in (None, "auto"):
            args += [flag, str(cfg[key])]
    for key, value in (cfg.get("sampling") or {}).items():
        if key not in SAMPLING_FLAGS:
            die(f"unknown sampling setting {key!r} in config.json (known: {', '.join(SAMPLING_FLAGS)})")
        if value is not None:
            args += [SAMPLING_FLAGS[key], str(value)]

    # persona.md: the chat template adds it to any chat that doesn't bring its own system prompt.
    kwargs = dict(cfg.get("chat_template_kwargs") or {})
    text = persona()
    if TEMPLATE.exists() and supported("--chat-template-file"):
        args += ["--chat-template-file", str(TEMPLATE)]
        if text:
            kwargs["llamakit_persona"] = text
    elif text and supported("--webui-config"):
        # No template to wrap (a Hugging Face model not downloaded when this folder was made), so offer
        # the persona to the web page as its default system prompt instead.
        args += ["--webui-config", json.dumps({"systemMessage": text}, ensure_ascii=False)]
    if kwargs and supported("--chat-template-kwargs"):
        args += ["--chat-template-kwargs", json.dumps(kwargs, ensure_ascii=False)]

    minutes = cfg.get("sleep_after_idle_minutes")
    if minutes and supported("--sleep-idle-seconds"):
        args += ["--sleep-idle-seconds", str(int(float(minutes) * 60))]
    if cfg.get("api_key"):
        args += ["--api-key", cfg["api_key"]]
    extra_args = [str(a) for a in cfg.get("extra_args") or []]
    if cfg.get("web_search"):
        args += web_search_args(cfg, supported, extra_args)
    if cfg.get("mcp"):
        args += agent_tool_args(cfg, supported, extra_args)
    if cfg.get("no_logging"):
        for arg in extra_args:
            if arg.split("=", 1)[0] in WRITES_CHATS:
                die(f"no_logging is on, but extra_args has {arg}, which writes to disk; remove one of them")
    return args + extra_args


def open_to_all(cfg: dict) -> bool:
    """True when the server listens beyond this computer without an API key."""
    return (cfg.get("host") or "127.0.0.1") not in LOOPBACK and not cfg.get("api_key")


def flag_names(args: list[str]) -> list[str]:
    return [a.split("=", 1)[0] for a in args]


def web_search_args(cfg: dict, supported, extra_args: list[str] = ()) -> list[str]:
    """llama-server runs websearch.py as an MCP server, and its web page offers the model the tools."""
    if not WEBSEARCH.exists():
        warn("web search is on in config.json but websearch.py is missing; `tkoc llama serve` puts it back")
        return []
    if not supported("--mcp-servers-json"):
        return []
    servers = {"mcpServers": {"web": {"command": sys.executable, "args": ["-I", str(WEBSEARCH)],
                                      "timeout_ms": 60000}}}
    args = ["--mcp-servers-json", json.dumps(servers)]
    # llama-server won't offer tools beyond 127.0.0.1 without an API key unless told this network is
    # trusted. `--docker` relies on the firewall for that; `--lan --no-key` chose open access. These
    # tools only reach public websites, never this computer or the local network. The flag is global,
    # though, so it's left out when extra_args brings tools that do reach this computer.
    if open_to_all(cfg) and supported("--allow-unauthenticated-tools"):
        others = [f for f in flag_names(extra_args) if f in SERVER_TOOLS]
        if others:
            warn(f"web search stays local-only: extra_args has {others[0]}, and without an API key "
                 "--allow-unauthenticated-tools would hand that to anyone who reaches this server")
        else:
            args.append("--allow-unauthenticated-tools")
    return args


def agent_tool_args(cfg: dict, supported, extra_args: list[str]) -> list[str]:
    """llama-server runs the servers in mcp.json (<agent>-mcp.py), and its web page offers their tools."""
    if "--mcp-servers-config" in flag_names(extra_args):
        return []  # extra_args already points llama-server at an MCP file
    if not MCP_JSON.exists():
        warn('"mcp" is on in config.json but mcp.json is missing; `tkoc llama new <model> -o <this folder> '
             '--force --mcp` puts it back')
        return []
    if open_to_all(cfg):
        warn("the model's own tools are off: this server listens beyond this computer without an API key, so "
             "anyone who reaches it could run them. `tkoc llama serve <name> --lan` (with a key) or --local turns "
             "them back on")
        return []
    if not supported("--mcp-servers-config"):
        return []
    return ["--mcp-servers-config", str(MCP_JSON)]


def off_command_line(args: list[str], help_text: str) -> tuple[list[str], dict]:
    """Move the API key and persona from the command line, which other accounts can read and the
    journal records, to the environment. A llama-server that can't take one there gets it as before."""
    env = {}
    for flag, name in (("--api-key", "LLAMA_API_KEY"), ("--webui-config", "LLAMA_ARG_UI_CONFIG"),
                       ("--chat-template-kwargs", "LLAMA_ARG_CHAT_TEMPLATE_KWARGS")):
        if args.count(flag) == 1 and f"(env: {name})" in help_text:
            at = args.index(flag)
            env[name] = args[at + 1]
            args = args[:at] + args[at + 2:]
    return args, env


def main():
    flags = sys.argv[1:]
    if any(f in ("-h", "--help") for f in flags):
        print(__doc__.strip())
        return
    dry_run = any(f in ("-n", "--dry-run") for f in flags)
    cfg = json.loads((HERE / "config.json").read_text())
    binary, extra, devices = pick_server(cfg)
    env = {**os.environ, **extra, **(cfg.get("env") or {})}
    help_run = subprocess.run([binary, "--help"], env=env, capture_output=True, text=True, timeout=60)
    help_text = help_run.stdout + help_run.stderr
    args, private = off_command_line(build_args(cfg, help_text), help_text)
    env.update(private)
    host = cfg.get("host") or "127.0.0.1"
    shown_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    device = ", ".join(devices) if devices else "CPU only: no llama-server here can use a GPU, so big models will be slow"
    print(f"model:        {cfg['name']}", file=sys.stderr)
    print(f"llama-server: {binary}" + "".join(f"  ({k}={v})" for k, v in extra.items()), file=sys.stderr)
    print(f"device:       {device}", file=sys.stderr)
    print(f"address:      http://{shown_host}:{cfg['port']}  (OpenAI API at /v1, model name \"{cfg['alias']}\")",
          file=sys.stderr)
    if cfg.get("web_search"):
        print("web search:   on (web_search: DuckDuckGo, web_fetch: read a page), in the web page's chat",
              file=sys.stderr)
    if cfg.get("mcp") and cfg.get("agent"):
        print(f"own tools:    {cfg['agent']}_* from {cfg['agent']}-mcp.py, checked against permissions.json",
              file=sys.stderr)
    if dry_run:
        env_prefix = [f"{k}={v}" for k, v in {**extra, **(cfg.get('env') or {}), **private}.items()]
        print(shlex.join(env_prefix + [binary] + args))
        return
    sys.stderr.flush()
    if cfg.get("no_logging"):
        env.pop("LLAMA_ARG_LOG_FILE", None)
        if not sys.stderr.isatty():  # in a terminal nothing is kept, so it can say everything there
            sys.exit(run_quietly(binary, args, env))
    os.execve(binary, [binary] + args, env)


def run_quietly(binary: str, args: list[str], env: dict) -> int:
    """no_logging under systemd: let llama-server's start-up through, so a model that can't load says why,
    then drop everything once it's listening. No chat exists before then, so none reaches the journal."""
    child = subprocess.Popen([binary] + args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
    stopping = False

    def stop(signum, _frame):
        nonlocal stopping
        stopping = True
        try:
            child.send_signal(signum)
        except OSError:
            pass

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stop)
    ready = False
    out = sys.stderr.buffer
    for line in child.stdout:
        if not ready:
            out.write(line)
            out.flush()
            if READY.search(line):
                ready = True
                print("serve.py: ready. Logging is off, so nothing more from llama-server is kept", file=sys.stderr,
                      flush=True)
    code = child.wait()
    if stopping:
        return 0
    if ready:  # only how it ended: what it was doing is exactly what isn't kept
        how = f"signal {signal.Signals(-code).name}" if code < 0 else f"exit code {code}"
        print(f"serve.py: llama-server stopped ({how})", file=sys.stderr, flush=True)
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    main()
