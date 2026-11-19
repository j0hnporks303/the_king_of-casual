#!/usr/bin/env python3
"""Turn any local model into a llama-server you open in your browser.

  %(prog)s list                         models on this machine, and the servers made from them
  %(prog)s new MODEL --serve --open     make a server for MODEL, start it, open it in the browser
  %(prog)s serve NAME [--open] [--at-login] [--docker | --lan | --local] [--web | --no-web]
                                        start a server in the background (or restart it);
                                        --docker also lets containers (Odysseus) use it,
                                        --lan also serves it to your local network,
                                        --web lets its chat search the web (DuckDuckGo)
  %(prog)s stop NAME                    stop it
  %(prog)s ports                        ports reachable beyond this computer (tkoc odysseus reads this)
  %(prog)s update [--nightly | --list | --use bNNNN]
                                        install or update llama.cpp's CUDA build in ~/.local
  %(prog)s new --help                   options: --name, --persona, --port, --ctx, ...

MODEL can be an Ollama model name or part of one ("huihui"), a .gguf file, part of a
.gguf file name under the models folder or ~/Downloads, or a Hugging Face repo such as
ggml-org/gemma-3-4b-it-GGUF:Q4_K_M (llama-server downloads it the first time it starts).

Servers live in <models folder>/servers/<name>/. The models folder is ~/Documents/Models
unless LLAMAKIT_MODELS says otherwise. Each server folder holds:
  config.json             settings, filled in from the model: file, port, context, sampling, idle sleep
  persona.md              the system prompt the server uses when a chat doesn't bring its own
  chat-template.jinja     the model's chat template, plus the few lines that apply persona.md
  serve.py                starts llama-server (finds one that can use your GPU)
  websearch.py            web_search (DuckDuckGo) and web_fetch, for the web page's chat
  llama-<name>.service    the systemd user unit `serve` runs it with
  README.md               what's what, and how to point other apps at it
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

KIT = Path(__file__).resolve().parent  # this tool, and the serve.py every server folder gets a copy of
MODELS = Path(os.environ.get("LLAMAKIT_MODELS") or Path.home() / "Documents/Models").expanduser()
SERVERS = MODELS / "servers"
SEARCH_DIRS = [MODELS, Path.home() / "Downloads"]
NOT_SEARCHED = {"ollama", "servers", "llamakit"}  # folders in MODELS that never hold loose .gguf files
FIRST_PORT = 8080
DEFAULT_CTX = 32768
DEFAULT_SLEEP_MINUTES = 10
SYSTEMD_USER = Path.home() / ".config/systemd/user"
PROG = os.environ.get("LLAMAKIT_PROG") or "llamakit"  # `tkoc llama` sets this, so messages match what you type

# llama.cpp's file_type numbers, used when the file name doesn't say how it was quantized
FTYPES = {0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 7: "Q8_0", 8: "Q5_0", 9: "Q5_1", 10: "Q2_K", 11: "Q3_K_S",
          12: "Q3_K_M", 13: "Q3_K_L", 14: "Q4_K_S", 15: "Q4_K_M", 16: "Q5_K_S", 17: "Q5_K_M", 18: "Q6_K",
          19: "IQ2_XXS", 20: "IQ2_XS", 21: "Q2_K_S", 22: "IQ3_XS", 23: "IQ3_XXS", 24: "IQ1_S", 25: "IQ4_NL",
          26: "IQ3_S", 27: "IQ3_M", 28: "IQ2_S", 29: "IQ2_M", 30: "IQ4_XS", 31: "IQ1_M", 32: "BF16",
          36: "TQ1_0", 37: "TQ2_0", 38: "MXFP4"}
QUANT_RE = re.compile(r"(?:^|[-_.])((?:UD-)?(?:I?Q\d(?:_[A-Z0-9]+)*|BF16|F16|F32|MXFP4(?:_MOE)?|TQ\d_\d))$", re.I)
GGUF_SAMPLING = {"temp": "temperature", "top_p": "top_p", "top_k": "top_k", "min_p": "min_p",
                 "penalty_repeat": "repeat_penalty"}
OLLAMA_SAMPLING = ("temperature", "top_p", "top_k", "min_p", "repeat_penalty", "presence_penalty")
DEFAULT_SAMPLING = {"temperature": 0.7, "top_p": 0.95, "top_k": 40, "min_p": 0.05}


class ModelError(Exception):
    pass


# ---------- reading GGUF metadata ----------

_SCALARS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}


def read_gguf(path: str | Path) -> dict:
    """A GGUF file's metadata. Long arrays (the vocabulary and so on) are skipped."""
    with open(path, "rb") as f:
        def number(fmt):
            size = struct.calcsize(fmt)
            return struct.unpack("<" + fmt, f.read(size))[0]

        def text():
            return f.read(number("Q")).decode("utf-8", "replace")

        def value(kind):
            if kind == 8:
                return text()
            if kind != 9:
                return number(_SCALARS[kind])
            item, count = number("I"), number("Q")
            if item == 8:
                if count > 64:
                    for _ in range(count):
                        f.seek(number("Q"), 1)
                    return None
                return [text() for _ in range(count)]
            if item not in _SCALARS:
                raise ModelError(f"{path}: unsupported GGUF array type {item}")
            size = struct.calcsize(_SCALARS[item])
            if count > 64:
                f.seek(size * count, 1)
                return None
            return list(struct.unpack(f"<{count}{_SCALARS[item]}", f.read(size * count)))

        if f.read(4) != b"GGUF":
            raise ModelError(f"{path} isn't a GGUF file, so llama-server can't load it")
        if number("I") < 2:
            raise ModelError(f"{path} uses GGUF version 1, which llama.cpp no longer reads")
        number("Q")  # tensor count
        meta = {}
        for _ in range(number("Q")):
            key = text()
            meta[key] = value(number("I"))
        return meta


# ---------- finding models ----------

@dataclass
class Source:
    origin: str                      # how it was found, for the README
    ref: str                         # what to pass to `new` to find it again
    name: str                        # readable model name
    model: str | None = None         # .gguf path
    hf_repo: str | None = None       # or a Hugging Face repo for llama-server to download
    mmproj: str | None = None        # vision projector
    quant: str | None = None
    system: str | None = None        # system prompt that came with the model (Ollama)
    params: dict = field(default_factory=dict)  # sampling settings that came with it (Ollama)
    size: int = 0


def split_quant(stem: str) -> tuple[str, str | None]:
    """'Qwen3-8B-Q4_K_M' -> ('Qwen3-8B', 'Q4_K_M')."""
    match = QUANT_RE.search(stem)
    if not match:
        return stem, None
    return stem[:match.start()].rstrip("-_."), match.group(1)


def model_name(raw: str) -> tuple[str, str | None]:
    """A readable name and the quantization, from a repo or file name."""
    raw = re.sub(r"-\d{5}-of-\d{5}$", "", raw)
    raw = re.sub(r"[-_.]gguf$", "", raw, flags=re.I)
    base, quant = split_quant(raw)
    return base or raw, quant


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "-", name.lower()).strip("-.") or "model"


def ollama_stores() -> list[Path]:
    stores = [MODELS / "ollama", Path("/var/lib/ollama/.ollama/models"), Path.home() / ".ollama/models"]
    if os.environ.get("OLLAMA_MODELS"):
        stores.insert(0, Path(os.environ["OLLAMA_MODELS"]))
    unique, seen = [], set()
    for store in stores:
        real = os.path.realpath(store)
        if real not in seen and (store / "manifests").is_dir():
            seen.add(real)
            unique.append(store)
    return unique


def ollama_models() -> dict[str, tuple[Path, Path]]:
    """{'name:tag': (manifest, store)} for every Ollama model this user can read."""
    found = {}
    for store in ollama_stores():
        for manifest in sorted((store / "manifests").rglob("*")):
            parts = manifest.relative_to(store / "manifests").parts
            if not manifest.is_file() or len(parts) < 3:
                continue
            host, *path, tag = parts
            if host == "registry.ollama.ai":
                namespace, model = path[:-1], path[-1]
                base = model if namespace == ["library"] else "/".join(namespace + [model])
            else:
                base = "/".join([host] + path)
            found.setdefault(f"{base}:{tag}", (manifest, store))
    return found


def from_ollama(name: str, manifest: Path, store: Path) -> Source:
    layers = {}
    for layer in json.loads(manifest.read_text()).get("layers", []):
        kind = layer.get("mediaType", "").rsplit(".", 1)[-1]  # model, projector, system, params, ...
        layers.setdefault(kind, store / "blobs" / layer["digest"].replace(":", "-"))
    if "model" not in layers:
        raise ModelError(f"{name} has no model file in Ollama (a cloud model?)")
    base, tag = name.rsplit(":", 1)
    stem, _ = model_name(base.split("/")[-1])
    tag_rest, quant = split_quant(tag)
    if tag != "latest" and tag_rest:
        stem = f"{stem}-{tag_rest}"
    params = {}
    if "params" in layers:
        try:
            params = json.loads(layers["params"].read_text())
        except (OSError, ValueError):
            pass
    system = layers["system"].read_text().strip() if "system" in layers else None
    projector = layers.get("projector")
    size = sum(p.stat().st_size for p in (layers["model"], projector) if p and p.exists())
    return Source(origin=f"Ollama model `{name}`", ref=name, name=stem, model=str(layers["model"]),
                  mmproj=str(projector) if projector else None, quant=quant, system=system,
                  params=params, size=size)


def is_extra_part(filename: str) -> bool:
    """True for mmproj files and the 2nd, 3rd... parts of a split model."""
    low = filename.lower()
    split = re.search(r"-(\d{5})-of-\d{5}\.gguf$", low)
    return "mmproj" in low or bool(split and int(split.group(1)) > 1)


def local_ggufs() -> list[Path]:
    found = set()
    for root in SEARCH_DIRS:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            here = Path(dirpath)
            depth = len(here.relative_to(root).parts)
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and not (here == MODELS and d in NOT_SEARCHED)
                           and (root == MODELS or depth < 3)]
            for filename in filenames:
                if filename.lower().endswith(".gguf") and not is_extra_part(filename):
                    found.add(here / filename)
    return sorted(found)


def find_mmproj(model: Path) -> Path | None:
    projectors = [p for p in model.parent.glob("*.gguf") if "mmproj" in p.name.lower()]
    for preferred in ("f16", "bf16", "f32", ""):
        for p in sorted(projectors):
            if preferred in p.name.lower():
                return p
    return None


def from_gguf(path: Path) -> Source:
    path = path.absolute()
    repo = next((part.split("--", 2)[-1] for part in path.parts if part.startswith("models--")), None)
    if not repo and (MODELS / "lmstudio") in path.parents:
        repo = path.parent.name  # LM Studio keeps models in <publisher>/<repo>/
    name, quant = model_name(repo or path.stem)
    if repo:
        quant = model_name(path.stem)[1]
    mmproj = find_mmproj(path)
    size = path.stat().st_size + (mmproj.stat().st_size if mmproj else 0)
    return Source(origin=f"file `{pretty(path)}`", ref=str(path), name=name, model=str(path),
                  mmproj=str(mmproj) if mmproj else None, quant=quant, size=size)


def resolve(query: str) -> Source:
    path = Path(query).expanduser()
    if path.is_file():
        return from_gguf(path)
    if path.is_dir():
        files = [p for p in sorted(path.glob("*.gguf")) if not is_extra_part(p.name)]
        if len(files) == 1:
            return from_gguf(files[0])
        raise ModelError(f"{path} holds {len(files)} model files; pass one of them")
    ollama = ollama_models()
    for exact in (query, f"{query}:latest"):
        if exact in ollama:
            return from_ollama(exact, *ollama[exact])
    needle = query.lower()
    matches = [("ollama", n) for n in ollama if needle in n.lower()]
    matches += [("file", p) for p in local_ggufs() if needle in pretty(p).lower()]
    if len(matches) == 1:
        kind, hit = matches[0]
        return from_ollama(hit, *ollama[hit]) if kind == "ollama" else from_gguf(hit)
    if matches:
        listing = "\n  ".join(str(hit) if kind == "ollama" else pretty(hit) for kind, hit in matches)
        raise ModelError(f"{query!r} matches more than one model; be more specific:\n  {listing}")
    if re.fullmatch(r"[\w.-]+/[\w.-]+(:[\w.-]+)?", query):
        repo, _, quant = query.partition(":")
        return Source(origin=f"Hugging Face repo `{query}` (downloaded the first time the server starts)", ref=query,
                      name=model_name(repo.split("/")[-1])[0], hf_repo=query, quant=quant or None)
    raise ModelError(f"no model matches {query!r}. See what's here with: {PROG} list")


# ---------- making the folder ----------

def pretty(path: Path | str) -> str:
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text.startswith(home + "/") else text


def gigabytes(size: int) -> str:
    return f"{size / 1e9:.1f} GB" if size else ""


def existing_servers() -> dict[Path, dict]:
    servers = {}
    for config in sorted(SERVERS.glob("*/config.json")):
        try:
            servers[config.parent] = json.loads(config.read_text())
        except (OSError, ValueError):
            pass
    return servers


def port_in_use(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def pick_port(taken: set[int]) -> int:
    for port in range(FIRST_PORT, FIRST_PORT + 500):
        if port not in taken and not port_in_use(port):
            return port
    raise ModelError("couldn't find a free port; pass --port")


def sampling_for(meta: dict, src: Source) -> dict:
    sampling = {}
    for key, name in GGUF_SAMPLING.items():
        if f"general.sampling.{key}" in meta:
            sampling[name] = meta[f"general.sampling.{key}"]
    for name in OLLAMA_SAMPLING:
        if name in src.params:
            sampling[name] = src.params[name]
    sampling = sampling or dict(DEFAULT_SAMPLING)
    return {k: round(v, 4) if isinstance(v, float) else v for k, v in sampling.items()}


def default_persona(name: str | None) -> str:
    who = f"You are {name}, an AI assistant" if name else "You are a helpful AI assistant"
    return (f"{who} running locally on this computer.\n\n"
            "- Answer first, then add detail only if it helps.\n"
            "- If you aren't sure about something, say so instead of guessing.\n"
            "- Put code in fenced blocks and name the language.\n")


PERSONA_WRAPPER = r"""{#- llamakit: when a chat brings no system prompt of its own, use persona.md (serve.py passes it in) and add today's date -#}
{%- if llamakit_persona is defined and llamakit_persona -%}
{%- if not messages or messages[0].role != 'system' -%}
{%- set llamakit_system = llamakit_persona -%}
{%- if strftime_now is defined -%}
{%- set llamakit_system = llamakit_system ~ '\n\nToday is ' ~ strftime_now('%A, %B %-d, %Y') ~ '.' -%}
{%- endif -%}
{%- set messages = [{'role': 'system', 'content': llamakit_system}] + messages -%}
{%- endif -%}
{%- endif -%}
"""
# Wrappers earlier versions of llamakit wrote, which `serve` swaps for the one above.
OLD_PERSONA_WRAPPERS = ["""{#- llamakit: when a chat brings no system prompt of its own, use persona.md (serve.py passes it in) -#}
{%- if llamakit_persona is defined and llamakit_persona -%}
{%- if not messages or messages[0].role != 'system' -%}
{%- set messages = [{'role': 'system', 'content': llamakit_persona}] + messages -%}
{%- endif -%}
{%- endif -%}
"""]
KIT_FILES = ("serve.py", "websearch.py")  # every server folder gets a copy; `serve` keeps them current


def refresh_kit_files(folder: Path) -> list[str]:
    """Bring a server folder's copies of llamakit's own files up to date. Returns what changed."""
    changed = []
    for name in KIT_FILES:
        source, copy = KIT / name, folder / name
        if not copy.exists() or copy.read_bytes() != source.read_bytes():
            shutil.copyfile(source, copy)
            copy.chmod(0o755)
            changed.append(name)
    template = folder / "chat-template.jinja"
    if template.exists():
        text = template.read_text()
        for old in OLD_PERSONA_WRAPPERS:
            if text.startswith(old):
                template.write_text(PERSONA_WRAPPER + text[len(old):])
                changed.append(template.name)
                break
    return changed


def readme(cfg: dict, folder: Path, unit: str, has_template: bool) -> str:
    info = cfg["model_info"]
    url, alias, name = url_of(cfg), cfg["alias"], folder.name
    facts = [("Model", f"`{cfg['model'] or cfg['hf_repo']}`"), ("From", info.get("source", ""))]
    size = ", ".join(str(x) for x in (info.get("parameters") and f"{info['parameters']} parameters",
                                      info.get("quantization"),
                                      info.get("file_size_gb") and f"{info['file_size_gb']} GB") if x)
    if size:
        facts.append(("Size", size))
    trained = info.get("trained_context")
    facts.append(("Context", f"{cfg['ctx_size']} tokens" + (f" (trained for {trained})" if trained else "")))
    facts.append(("Vision", "yes, you can attach images" if cfg.get("mmproj") else "no"))
    if "thinking" in info:
        facts.append(("Thinks before answering", "yes" if info["thinking"] else "no"))
    facts.append(("Address", f"{url}  (OpenAI API: {url}/v1, model `{alias}`)"))
    if on_lan(cfg):
        network = " or ".join(lan_urls(cfg)) or "all network interfaces"
        facts.append(("On your network", network + (" (API key: `api_key` in config.json, also shown by `{PROG} list`)"
                                                     if cfg.get("api_key") else " (no API key: anyone on the network can use it)")))
    elif access_of(cfg) == "docker":
        facts.append(("For Docker containers", f"`{docker_url(cfg)}` (in Odysseus: Settings > Add Models > Add Local Models)"))
    table = "\n".join(f"| {k} | {v} |" for k, v in facts)
    description = f"{info['description']}\n\n" if info.get("description") else ""
    if has_template:
        persona_text = ("`persona.md` is the system prompt. The server adds it, with today's date, to every chat that "
                        "doesn't bring its own: new chats on the web page, and requests from other apps. A system prompt "
                        "you set in the page's settings, or one another app sends, replaces it for that chat.")
    else:
        persona_text = ("`persona.md` is the web page's default system prompt. The model's chat template wasn't available "
                        "when this folder was made (the model downloads on first start), so the server can't add it by "
                        "itself; other apps send their own system prompt. The page remembers its settings per browser, so "
                        "after editing persona.md, reset the page's settings to pick it up. Rebuilding this folder once "
                        "the model has downloaded makes the server apply it everywhere.")
    thinking_tip = ('  - `chat_template_kwargs`: options for the chat template, e.g. `{"enable_thinking": false}` '
                    "to skip the thinking step.\n" if info.get("thinking") else
                    "  - `chat_template_kwargs`: options for the chat template.\n")
    ollama_note = ""
    if "Ollama" in info.get("source", ""):
        ollama_note = ("- The model file belongs to Ollama. If you `ollama rm` it, this server stops working; pull it "
                       "again and rebuild (below).\n"
                       "- Ollama and this server each load their own copy into VRAM. Ollama lets go after 5 idle "
                       "minutes; `ollama stop <model>` frees it straight away.\n")
    sleep = cfg.get("sleep_after_idle_minutes")
    sleep_text = (f"After {sleep} idle minutes it unloads the model to free the GPU; the next message loads it "
                  "again in a few seconds." if sleep else "It keeps the model loaded the whole time it runs.")
    if cfg.get("web_search"):
        web_text = f"""On. In the web page's chat the model can use two tools, which `websearch.py` provides:

  - `web_search` searches DuckDuckGo and returns titles, addresses and snippets.
  - `web_fetch` reads a web page as plain text. It only reaches public websites, never this computer or
    your local network.

The page asks before each tool call; choose "always allow" to stop it asking. Other apps that call the
API (Odysseus, for one) bring their own tools and don't get these. Turn it off with
`{PROG} serve {name} --no-web`."""
    else:
        web_text = f"Off. Turn it on with `{PROG} serve {name} --web`."
    return f"""# {cfg['name']}

{description}| | |
|---|---|
{table}

## Open it

```bash
{PROG} serve {name} --open       # start it in the background and open {url}
{PROG} serve {name} --at-login   # ...and start it every time you log in
{PROG} serve {name} --docker     # also let Docker containers on this computer (Odysseus) use it
{PROG} serve {name} --lan        # also serve it to your local network, protected by an API key
{PROG} serve {name} --local      # back to this computer only
{PROG} serve {name} --web        # let it search the web (--no-web to stop)
{PROG} stop {name}               # stop it (and stop starting it at login)
{PROG} list                      # every server, its addresses, and whether it's running
```

The server keeps running after you close the terminal. {sleep_text} Running `{PROG} serve {name}`
again restarts it, which is how changes to `persona.md` or `config.json` take effect.

Other apps can use it too: base URL `{url}/v1`, model `{alias}`, {"the API key from config.json" if cfg.get("api_key") else "any API key"}.

## Persona

{persona_text}

## Web search

{web_text}

## Settings

`config.json`, applied when the server (re)starts:

  - `ctx_size`: tokens of context. `"auto"` lets llama.cpp choose the most that fits in VRAM.
  - `gpu_layers`: `"auto"` fits as much as it can on the GPU, `"all"` forces everything there, or a number.
  - `sampling`: `temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty`, `presence_penalty`.
  - `sleep_after_idle_minutes`: when to unload the model; `null` keeps it loaded.
{thinking_tip}  - `access`, `host` and `api_key`: set by `{PROG} serve {name}` with `--local` (this computer only),
    `--docker` (containers on this computer too, no key; your firewall keeps the LAN out) or `--lan`
    (every network interface, with a key; add `--no-key` for open access).
  - `web_search`: `true` gives the web page's chat the web tools above; set by `--web` and `--no-web`.
    While it's on, llama-server only accepts browser requests from its own page (CORS); to let another
    site's page call the API, add `["--cors-origins", "https://that.site"]` to `extra_args`.
  - `llama_server`: `"auto"` or the path to a specific llama-server. `env` adds environment variables.
  - `extra_args`: any other llama-server flags, e.g. `["--parallel", "2"]`.

`serve.py` and `websearch.py` are llamakit's own; `{PROG} serve {name}` refreshes them, so keep your changes in
`config.json` and `persona.md`.

To rebuild this folder from the model (refreshes the model files, chat template and `serve.py`; keeps `persona.md`,
the name, the port and every setting above):

```bash
{PROG} new "{info.get('source_ref') or cfg['model'] or cfg['hf_repo']}" -o "{folder}" --force
```

## Good to know

{ollama_note}- Its log: `journalctl --user -u {unit} -f`
- `./serve.py --dry-run` shows which llama-server and GPU it would use and the full command;
  `./serve.py` runs it in the foreground instead of through systemd.
"""


def unit_file(cfg: dict, folder: Path) -> str:
    return f"""[Unit]
Description=llama-server: {cfg['name']}
After=network.target

[Service]
ExecStart={sys.executable} "{folder}/serve.py"
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=5
TimeoutStopSec=30

[Install]
WantedBy=default.target
"""


def cmd_new(args) -> int:
    src = resolve(args.model)
    meta = read_gguf(src.model) if src.model else {}
    arch = meta.get("general.architecture")
    trained = meta.get(f"{arch}.context_length") if arch else None
    template = meta.get("tokenizer.chat_template") or ""

    folder = Path(args.out).expanduser().absolute() if args.out else SERVERS / slugify(args.name or src.name)
    old = {}
    if (folder / "config.json").exists():
        if not args.force:
            raise ModelError(f"{pretty(folder)} already exists. Add --force to rebuild it "
                             "(that keeps persona.md, the name, the port and your settings)")
        old = json.loads((folder / "config.json").read_text())
    name = args.name or old.get("name") or src.name
    slug = slugify(args.name) if args.name else old.get("alias") or slugify(name)

    if args.port:
        port = args.port
    elif old.get("port"):
        port = old["port"]
    else:
        port = pick_port({c.get("port") for f, c in existing_servers().items() if f != folder})
    if args.ctx:
        ctx = args.ctx if args.ctx == "auto" else int(args.ctx)
    else:
        ctx = min(trained, DEFAULT_CTX) if trained else DEFAULT_CTX

    info = {
        "source": src.origin,
        "source_ref": src.ref,
        "model_name": src.name,
        "architecture": arch,
        "parameters": meta.get("general.size_label"),
        "quantization": src.quant or FTYPES.get(meta.get("general.file_type")),
        "trained_context": trained,
        "file_size_gb": round(src.size / 1e9, 1) if src.size else None,
        "vision": bool(src.mmproj),
        "thinking": any(t in template for t in ("enable_thinking", "<think>", "reasoning_content")) if template else None,
        "license": meta.get("general.license"),
        "description": meta.get("general.description"),
    }
    cfg = {
        "name": name,
        "alias": slug,
        "model": src.model,
        "mmproj": src.mmproj,
        "hf_repo": src.hf_repo,
        "host": "127.0.0.1",
        "port": port,
        "ctx_size": ctx,
        "gpu_layers": "auto",
        "sampling": sampling_for(meta, src),
        "sleep_after_idle_minutes": DEFAULT_SLEEP_MINUTES,
        "chat_template_kwargs": {},
        "api_key": None,
        "web_search": True,
        "llama_server": "auto",
        "env": {},
        "extra_args": [],
        "model_info": {k: v for k, v in info.items() if v not in (None, "")},
    }
    # A rebuild refreshes what comes from the model and keeps what you tuned.
    for key in ("ctx_size", "gpu_layers", "sampling", "sleep_after_idle_minutes", "chat_template_kwargs",
                "web_search", "llama_server", "env", "extra_args"):
        if key in old and not (key == "ctx_size" and args.ctx):
            cfg[key] = old[key]
    if args.no_web:
        cfg["web_search"] = False
    cfg["host"], cfg["api_key"] = old.get("host") or "127.0.0.1", old.get("api_key")
    if old.get("access"):
        cfg["access"] = old["access"]
    apply_network(cfg, "lan" if args.lan else "docker" if args.docker else None, key=not args.no_key)

    if args.persona_file:
        persona, persona_from = Path(args.persona_file).expanduser().read_text(), f"from {args.persona_file}"
    elif args.persona:
        persona, persona_from = args.persona, "from --persona"
    elif (folder / "persona.md").exists():
        persona, persona_from = None, "kept the existing one"
    elif src.system:
        persona, persona_from = src.system, "the system prompt that came with the Ollama model"
    else:
        persona, persona_from = default_persona(args.name), "a short generic one; edit it to taste"

    unit = f"llama-{slug}.service"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    if persona is not None:
        (folder / "persona.md").write_text(persona.rstrip() + "\n")
    if template:
        (folder / "chat-template.jinja").write_text(PERSONA_WRAPPER + template)
    for kit_file in KIT_FILES:
        shutil.copyfile(KIT / kit_file, folder / kit_file)
        (folder / kit_file).chmod(0o755)
    for stale in [*folder.glob("llama-*.service"), folder / "chat.py", folder / "server.log",
                  *([] if template else [folder / "chat-template.jinja"])]:
        if stale.name != unit:
            stale.unlink(missing_ok=True)  # files older versions of llamakit made
    (folder / unit).write_text(unit_file(cfg, folder))
    (folder / "README.md").write_text(readme(cfg, folder, unit, bool(template)))

    details = ", ".join(x for x in (info["parameters"], info["quantization"], gigabytes(src.size),
                                    "vision" if src.mmproj else "", "thinks" if info["thinking"] else "") if x)
    print(f"{'Rebuilt' if old else 'Made'} {pretty(folder)}/")
    print(f"  model     {src.name}" + (f"  ({details})" if details else ""))
    print(f"  context   {cfg['ctx_size']} tokens" + (f" (trained for {trained})" if trained else ""))
    print("  sampling  " + ", ".join(f"{k} {v}" for k, v in cfg["sampling"].items()))
    print(f"  persona   persona.md: {persona_from}")
    print("  web       " + ("web_search (DuckDuckGo) and web_fetch, in the web page's chat" if cfg["web_search"]
                            else "off (--web on `serve` turns it on)"))
    check = subprocess.run([sys.executable, str(folder / "serve.py"), "--dry-run"], capture_output=True, text=True)
    for line in check.stderr.strip().splitlines():
        if line.startswith(("llama-server:", "device:")):
            label, _, rest = line.partition(":")
            print(f"  {label.replace('llama-server', 'runs on'):<9} {rest.strip()}")
        elif line.startswith("serve.py:"):
            print(f"  {line}")
    print(f"  address   {url_of(cfg)}")
    for line in network_lines(cfg):
        label, _, rest = line.strip().partition(":")
        print(f"  {label.split('/')[0].lower():<9} {rest.strip()}")
    if args.serve or args.open or args.at_login or args.docker or args.lan:
        print()
        return serve_folder(folder, args.open, args.at_login)
    if server_state(folder)[0] == "running":
        print(f"\nIt's running with the old settings; restart it with:  {PROG} serve {folder.name}")
    else:
        print(f"\nStart it with:  {PROG} serve {folder.name} --open")
    return 0


# ---------- running servers (systemd user units) ----------

def systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        raise ModelError(f"systemctl --user {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
    return result


def url_of(cfg: dict) -> str:
    host = cfg.get("host") or "127.0.0.1"
    return f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{cfg['port']}"


# ---------- serving to the local network ----------

KEY_LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i: easy to type on a phone


def new_api_key() -> str:
    """Four groups of four, e.g. 'k7fq-2mzt-xh9c-wp3n' (about 79 bits)."""
    return "-".join("".join(secrets.choice(KEY_LETTERS) for _ in range(4)) for _ in range(4))


def access_of(cfg: dict) -> str:
    """Who can reach the server: 'local' (this computer), 'docker' (containers on this
    computer, e.g. Odysseus) or 'lan' (other devices on the network too)."""
    if cfg.get("access") in ("local", "docker", "lan"):
        return cfg["access"]
    return "lan" if (cfg.get("host") or "127.0.0.1") in ("0.0.0.0", "::") else "local"


def on_lan(cfg: dict) -> bool:
    return access_of(cfg) == "lan"


def docker_url(cfg: dict) -> str:
    return f"http://host.docker.internal:{cfg['port']}/v1"


def firewall_running() -> bool:
    return any(subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0
               for unit in ("nftables", "firewalld"))


def lan_urls(cfg: dict) -> list[str]:
    """How other devices on the network reach this server: its LAN address, and NAME.local if mDNS is on."""
    if not on_lan(cfg):
        return []
    urls = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # sends nothing; just picks the interface the default route uses
            address = s.getsockname()[0]
        if not address.startswith("127."):
            urls.append(f"http://{address}:{cfg['port']}")
    except OSError:
        pass
    if subprocess.run(["systemctl", "is-active", "--quiet", "avahi-daemon"]).returncode == 0:
        urls.append(f"http://{socket.gethostname().split('.')[0]}.local:{cfg['port']}")
    return urls


def apply_network(cfg: dict, access: str | None, key: bool = True) -> bool:
    """--local / --docker / --lan: set access, host and api_key in cfg. Returns True if anything changed."""
    before = (access_of(cfg), cfg.get("host"), cfg.get("api_key"))
    if access == "lan":
        cfg["host"] = "0.0.0.0"
        if not key:
            cfg["api_key"] = None
        elif not cfg.get("api_key"):
            cfg["api_key"] = new_api_key()
    elif access == "docker":
        # Containers reach the host through Docker's bridges, so it must listen beyond 127.0.0.1.
        # The firewall (tkoc's) is what keeps the LAN out, so there's no key for Odysseus to need.
        cfg["host"], cfg["api_key"] = "0.0.0.0", None
    elif access == "local":
        cfg["host"], cfg["api_key"] = "127.0.0.1", None
    if access:
        cfg["access"] = access
    return (access_of(cfg), cfg.get("host"), cfg.get("api_key")) != before


def network_lines(cfg: dict) -> list[str]:
    access, port = access_of(cfg), cfg["port"]
    if access == "docker":
        lines = [f"  Odysseus/Docker: {docker_url(cfg)}   (Odysseus: Settings > Add Models > Add Local Models)"]
        if firewall_running():
            lines.append("  firewall:        containers get through only once it lets them; with tkoc: tkoc odysseus on")
        else:
            lines.append("  note:            no firewall is running, so other devices on your network can reach it too, "
                         "without a key (--lan adds one)")
        return lines
    if access != "lan":
        return []
    urls = lan_urls(cfg)
    lines = [f"  your network:    {'  or  '.join(urls) if urls else '(no network address found)'}"]
    if cfg.get("api_key"):
        lines.append(f"  API key:         {cfg['api_key']}   (each browser asks for it once; other apps send it as their API key)")
    else:
        lines.append("  API key:         none, so anyone on your network can use it")
    if firewall_running():
        lines.append(f"  firewall:        a firewall is running, so other devices get through only once it allows TCP {port}")
    return lines


def cmd_ports(_args) -> int:
    """The ports of servers that listen beyond this computer, one per line (tkoc odysseus reads this)."""
    ports = sorted({cfg["port"] for cfg in existing_servers().values()
                    if access_of(cfg) != "local" and isinstance(cfg.get("port"), int)})
    for port in ports:
        print(port)
    return 0


def unit_path(folder: Path) -> Path:
    units = sorted(folder.glob("llama-*.service"))
    if len(units) != 1:
        raise ModelError(f"{pretty(folder)} should hold exactly one llama-*.service file; rebuild it with --force")
    return units[0]


def find_server(name: str) -> Path:
    path = Path(name).expanduser()
    if (path / "config.json").exists():
        return path.absolute()
    servers = list(existing_servers())
    for folder in servers:
        if folder.name == name:
            return folder
    matches = [f for f in servers if name.lower() in f.name.lower()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ModelError(f"{name!r} matches more than one server: {', '.join(f.name for f in matches)}")
    raise ModelError(f"no server matches {name!r}. See them with `{PROG} list`, or make one with `{PROG} new <model>`")


def health(url: str) -> int | None:
    try:
        with urllib.request.urlopen(url + "/health", timeout=3) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code
    except OSError:
        return None


def server_state(folder: Path) -> tuple[str, bool]:
    """('running' | 'starting' | 'failed' | 'stopped', starts at login?) for a server folder."""
    try:
        unit = unit_path(folder).name
    except ModelError:
        return "stopped", False
    shown = systemctl("show", unit, "-p", "ActiveState", "-p", "SubState", "-p", "UnitFileState", check=False).stdout
    props = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    at_login = props.get("UnitFileState") == "enabled"
    if props.get("ActiveState") == "active":
        return "running", at_login
    if props.get("ActiveState") == "activating":
        return ("failed" if props.get("SubState") == "auto-restart" else "starting"), at_login
    return ("failed" if props.get("ActiveState") == "failed" else "stopped"), at_login


def journal_tail(unit: str, since: float, lines: int = 25) -> str:
    """The last lines the unit logged since `since` (a time.time() value)."""
    out = subprocess.run(["journalctl", "--user", "-u", unit, "--since", f"@{int(since) - 1}", "-n", str(lines),
                          "--no-pager", "-o", "cat"], capture_output=True, text=True).stdout.strip()
    return "\n".join("    " + line for line in out.splitlines()) or "    (no log)"


def serve_folder(folder: Path, open_browser: bool = False, at_login: bool = False,
                 access: str | None = None, key: bool = True, web: bool | None = None) -> int:
    cfg = json.loads((folder / "config.json").read_text())
    unit_file_path, url = unit_path(folder), url_of(cfg)
    unit = unit_file_path.name
    changed = apply_network(cfg, access, key)
    web_changed = web is not None and bool(cfg.get("web_search")) != web
    if web is not None:
        cfg["web_search"] = web
    if changed or web_changed:
        (folder / "config.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    refreshed = refresh_kit_files(folder)
    (folder / "README.md").write_text(readme(cfg, folder, unit, (folder / "chat-template.jinja").exists()))
    if refreshed:
        print(f"Updated {', '.join(refreshed)} from llamakit.")
    if changed:
        print({"lan": "Now serving to your local network.",
               "docker": "Now serving to this computer and its Docker containers (Odysseus).",
               "local": "Now serving to this computer only."}[access_of(cfg)])
    if web_changed:
        print("Web search is on: web_search (DuckDuckGo) and web_fetch, in the web page's chat."
              if web else "Web search is off.")
    state, _ = server_state(folder)
    if state != "running" and port_listening(cfg["port"]):
        raise ModelError(f"port {cfg['port']} is already taken by something else; "
                         f"change \"port\" in {pretty(folder / 'config.json')}")
    # Point systemd at this folder's unit (replacing a link left by an older folder of the same name).
    link = SYSTEMD_USER / unit
    if link.is_symlink() and os.readlink(link) != str(unit_file_path):
        link.unlink()
    elif link.exists() and not link.is_symlink():
        raise ModelError(f"{link} already exists and isn't from llamakit; remove it or give this server another --name")
    if not link.is_symlink():
        systemctl("link", str(unit_file_path))
    systemctl("daemon-reload")
    since = time.time()
    systemctl("restart" if state == "running" else "start", unit)
    if at_login:
        systemctl("enable", unit)
    print(f"{'Restarting' if state == 'running' else 'Starting'} {cfg['name']} ...", flush=True)

    started, progress = time.monotonic(), False
    while health(url) != 200:
        state, _ = server_state(folder)
        if state in ("failed", "stopped"):
            systemctl("stop", unit, check=False)
            raise ModelError(f"the server didn't start. Its log:\n{journal_tail(unit, since)}")
        if time.monotonic() - started > 900:
            raise ModelError(f"still not ready after 15 minutes; its log: journalctl --user -u {unit} -f")
        if sys.stdout.isatty():
            print(f"\r  loading the model... {time.monotonic() - started:.0f}s", end="", flush=True)
            progress = True
        time.sleep(0.5)
    if progress:
        print("\r\033[K", end="")
    print(f"Ready after {time.monotonic() - started:.0f}s")
    print(f"  {'this computer:':<17}{url}")
    for line in network_lines(cfg):
        print(line)
    if at_login:
        print("It will also start whenever you log in.")
    if open_browser:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    return 0


def cmd_serve(args) -> int:
    access = "lan" if args.lan else "docker" if args.docker else "local" if args.local else None
    web = True if args.web else False if args.no_web else None
    return serve_folder(find_server(args.name), args.open, args.at_login, access, key=not args.no_key, web=web)


def cmd_stop(args) -> int:
    folder = find_server(args.name)
    unit = unit_path(folder).name
    state, at_login = server_state(folder)
    if state == "stopped" and not at_login:
        print(f"{folder.name} isn't running.")
        return 0
    systemctl("stop", unit, check=False)
    if at_login:
        systemctl("disable", unit)
    print(f"Stopped {folder.name}" + (", and it won't start at login any more." if at_login else "."))
    return 0


def describe_running(cfg: dict) -> str:
    headers = {"Authorization": f"Bearer {cfg['api_key']}"} if cfg.get("api_key") else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url_of(cfg) + "/props", headers=headers), timeout=3) as resp:
            return "running, model asleep" if json.load(resp).get("is_sleeping") else "running"
    except (OSError, ValueError):
        return "running"


def cmd_list(_args) -> int:
    ollama = ollama_models()
    if ollama:
        print("Ollama models:")
        for name, (manifest, store) in sorted(ollama.items()):
            try:
                src = from_ollama(name, manifest, store)
                print(f"  {name:<64} {gigabytes(src.size):>8}{'  vision' if src.mmproj else ''}")
            except (ModelError, OSError, ValueError) as err:
                print(f"  {name:<64} ({err})")
    files = local_ggufs()
    if files:
        print("\n.gguf files:")
        for path in files:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            print(f"  {pretty(path):<64} {gigabytes(size):>8}")
    if not ollama and not files:
        print("No models found in Ollama, ~/Documents/Models or ~/Downloads.")
    servers = existing_servers()
    if servers:
        print(f"\nServers ({pretty(SERVERS)}/):")
        for folder, cfg in servers.items():
            state, at_login = server_state(folder)
            if state == "running":
                state = describe_running(cfg)
            extras = "".join(note for note, on in ((", starts at login", at_login),
                                                    (", web search", cfg.get("web_search"))) if on)
            print(f"  {folder.name:<44} {url_of(cfg):<24} {state}{extras}")
            if on_lan(cfg):
                key = f"API key {cfg['api_key']}" if cfg.get("api_key") else "no API key"
                print(f"  {'':<44} {'  or  '.join(lan_urls(cfg)) or 'all network interfaces'}   ({key})")
            elif access_of(cfg) == "docker":
                print(f"  {'':<44} {docker_url(cfg)}   (for Docker containers, e.g. Odysseus)")
    print(f"\nMake one:   {PROG} new <model name, or part of it> --serve --open")
    if servers:
        print(f"Start one:  {PROG} serve <server name> --open")
    return 0


def main() -> int:
    if sys.argv[1:2] == ["update"]:
        updater = str(KIT / "update-llama-cpp.py")
        os.execv(sys.executable, [sys.executable, updater, *sys.argv[2:]])
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__.split("\n\n")[0],
                                     epilog=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("list", help="show the models on this machine and the servers made from them")
    new = commands.add_parser("new", help="make a server folder for a model")
    new.add_argument("model", help="Ollama name, .gguf path, part of either, or org/repo[:quant] on Hugging Face")
    new.add_argument("--name", help="name for the folder, the API model name and the persona (default: from the model)")
    new.add_argument("--persona", help="system prompt text (default: the model's own, or a short generic one)")
    new.add_argument("--persona-file", help="read the system prompt from this file")
    new.add_argument("--port", type=int, help=f"port to serve on (default: the first free one from {FIRST_PORT})")
    new.add_argument("--ctx", help=f"context size in tokens, or 'auto' (default: the model's, at most {DEFAULT_CTX})")
    new.add_argument("-o", "--out", help="where to make the folder (default: servers/<name>)")
    new.add_argument("--force", action="store_true",
                     help="rebuild an existing folder (keeps persona.md, the name, the port and your settings)")
    new.add_argument("--serve", action="store_true", help="start it in the background once it's made")
    new.add_argument("--open", action="store_true", help="start it and open it in your browser")
    new.add_argument("--at-login", action="store_true", help="start it now and every time you log in")
    new_net = new.add_mutually_exclusive_group()
    new_net.add_argument("--docker", action="store_true", help="let Docker containers on this computer (Odysseus) use it too")
    new_net.add_argument("--lan", action="store_true", help="serve it to your local network too, protected by an API key")
    new.add_argument("--no-key", action="store_true", help="with --lan: no API key, so anyone on the network can use it")
    new.add_argument("--no-web", action="store_true",
                     help="leave out web search (otherwise the web page's chat can search DuckDuckGo and read pages)")
    serve = commands.add_parser("serve", help="start a server in the background (restarts it if it's running)")
    serve.add_argument("name", help="server folder name, or part of it")
    serve.add_argument("--open", action="store_true", help="open it in your browser once it's ready")
    serve.add_argument("--at-login", action="store_true", help="also start it every time you log in")
    network = serve.add_mutually_exclusive_group()
    network.add_argument("--docker", action="store_true", help="let Docker containers on this computer (Odysseus) use it too")
    network.add_argument("--lan", action="store_true", help="serve it to your local network too, protected by an API key")
    network.add_argument("--local", action="store_true", help="serve it to this computer only (and drop the API key)")
    serve.add_argument("--no-key", action="store_true", help="with --lan: no API key, so anyone on the network can use it")
    web = serve.add_mutually_exclusive_group()
    web.add_argument("--web", action="store_true",
                     help="let the web page's chat search DuckDuckGo (web_search) and read pages (web_fetch)")
    web.add_argument("--no-web", action="store_true", help="turn web search off")
    commands.add_parser("ports", help="ports of the servers reachable beyond this computer (for tkoc odysseus)")
    # Listed for help only: main() hands `update` and its arguments to update-llama-cpp.py untouched.
    commands.add_parser("update", help="install or update llama.cpp's CUDA build (update --help for options)")
    stop = commands.add_parser("stop", help="stop a server (and stop starting it at login)")
    stop.add_argument("name", help="server folder name, or part of it")
    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return 0

    if getattr(args, "no_key", False) and not args.lan:
        parser.error("--no-key goes with --lan")
    ctx = getattr(args, "ctx", None)
    if ctx and ctx != "auto" and not ctx.isdigit():
        parser.error("--ctx takes a number of tokens or 'auto'")
    handlers = {"new": cmd_new, "serve": cmd_serve, "stop": cmd_stop, "list": cmd_list, "ports": cmd_ports}
    try:
        return handlers[args.command](args)
    except ModelError as err:
        print(f"llamakit: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
