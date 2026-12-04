# tkoc llama (llamakit)

Turns any local model into a llama-server you open in your browser, with its own settings and persona, and lets it search the web with DuckDuckGo. Add `--mcp` and it also gets its own sandboxed file and shell tools; add `--acp` and it becomes an agent in PyCharm.

```bash
tkoc llama list                                   # models on this machine, and your servers with their addresses
tkoc llama new                                    # what can go after `new`, and the Ollama models you have
tkoc llama new huihui --serve --open              # make a server for an Ollama model, start it, open it
tkoc llama new verb "Spaghetti Monster"           # ...and give it a title (folder: servers/spaghetti-monster)
tkoc llama new ./Modelfile                        # from an Ollama Modelfile: its FROM, SYSTEM and PARAMETERs
tkoc llama new ~/Downloads/Some-Model-Q4_K_M.gguf Nova --persona "You are Nova. Be brief." --serve
tkoc llama new ggml-org/gemma-3-4b-it-GGUF:Q4_K_M # Hugging Face; downloads the first time it starts
tkoc llama new huihui --name Nova --mcp --acp --web-serve --no-logging --serve --open
tkoc llama new huihui --name Nova --all           # the same thing: every extra, --no-logging included

tkoc llama serve nova --open                      # start (or restart) a server and open its page
tkoc llama serve nova --at-login                  # ...and start it every time you log in
tkoc llama serve nova --docker                    # also let Docker containers here (Odysseus) use it
tkoc llama serve nova --lan                       # also serve it to your local network, with an API key
tkoc llama serve nova --local                     # back to this computer only
tkoc llama serve nova --web                       # let its chat search the web (DuckDuckGo); --no-web stops it
tkoc llama stop nova                              # stop it (and stop starting it at login)
tkoc llama rm nova                                # delete it: asks first, and the model itself stays
tkoc llama update                                 # install or update llama.cpp's CUDA build
```

The model comes first and the title second, but `new verb Modelfile` works too: a word that's a file on disk is the model. Server names can be shortened to any unique part (`tkoc llama serve huihui`), except by `rm`, which takes the whole name. `tkoc llama` with nothing after it is `tkoc llama list`.

This folder is the tool: `llamakit.py`, the `serve.py` and `websearch.py` every server gets a copy of, `agent-mcp.py`, `agent-acp.py` and `agent-permissions.json` for servers made with `--mcp` / `--acp`, and `update-llama-cpp.py`. `tkoc llama` runs `llamakit.py` through `tools/llama.sh`, which refuses to run as root, because your servers are your own systemd user services. The standalone `llamakit` command, a link in `~/.local/bin`, is the same tool under its own name.

`tkoc llama` never touches the firewall. That stays the job of `tkoc odysseus on|off` (see below).

## What you get

Each server lives in `~/Documents/Models/servers/<name>/`. Set `LLAMAKIT_MODELS` to use a different models folder. Each one runs in the background as a systemd user service, so closing the terminal doesn't stop it.

Its page, llama.cpp's own chat interface, is at `http://127.0.0.1:<port>`. The first server got 8081, because 8080 is taken on this machine (SearXNG, part of the Odysseus stack). Other apps can use the same server through its OpenAI-compatible API at `http://127.0.0.1:<port>/v1`.

| File | What it is |
|---|---|
| `config.json` | Every setting, filled in from the model: model file, vision projector, port, context size, GPU layers, sampling, idle sleep. |
| `persona.md` | The system prompt. |
| `chat-template.jinja` | The model's own chat template, plus a few lines that apply `persona.md` and today's date. |
| `serve.py` | Starts llama-server with all of the above. systemd runs it, and `./serve.py --dry-run` shows the exact command. |
| `websearch.py` | The web search tools (see [Web search](#web-search)). |
| `llama-<name>.service` | The systemd unit `tkoc llama serve` uses. |
| `README.md` | The model's facts, and every setting explained. |

With `--mcp` (and `--acp`), where `<agent>` is a short name taken from the model's name (`nova`, `huihui`, `elliot`):

| File | What it is |
|---|---|
| `<agent>-mcp.py` | The model's own tools, `<agent>_read_file`, `<agent>_run_command` and eight more, as an MCP server (see [Its own tools](#its-own-tools)). |
| `permissions.json` | What those tools may do: rules that allow, ask about or deny each call. |
| `mcp.json` | How llama-server starts `<agent>-mcp.py`. |
| `workspace/` | The sandbox: the only place the tools can change anything. |
| `audit.jsonl` | Every tool call, unless `--no-logging`. |
| `<agent>-acp.py` | The same model and tools as an agent in PyCharm (see [In PyCharm](#in-pycharm)). |

## Web search

New servers can search the web. In the server's own chat page, the model gets two tools:

- **`web_search`** searches DuckDuckGo and returns titles, addresses and snippets. It can limit results to the past day, week, month or year.
- **`web_fetch`** reads a page as plain text, without the menus, footers and scripts. Long pages come in pieces the model can page through.

The model decides when to use them: ask about something recent and it searches, reads a page or two, and answers with the addresses it used. The page asks before each tool call. Choose "always allow" for the two web tools to stop it asking.

```bash
tkoc llama serve nova --web       # turn it on for a server (servers made before web search start with it off)
tkoc llama serve nova --no-web    # turn it off
./websearch.py --search "fedora 45 release" --time week    # try the search by hand, in a server folder
./websearch.py --fetch https://example.com
```

How it works:

- `websearch.py` is a small MCP server written with only the Python standard library. With `"web_search": true` in `config.json`, `serve.py` passes it to llama-server with `--mcp-servers-json`. llama-server starts it when the model calls a tool, and offers the tools to its web page.
- Only that page gets the tools. Apps that call the API, Odysseus included, send their own tools and never see these. Odysseus searches through its own SearXNG.
- `web_fetch` only reaches public addresses. It refuses this computer, your local network, link-local addresses such as cloud metadata, and anything a name or redirect resolves to among those. It connects to the address it checked, so DNS can't change the answer in between.
- Searches go to DuckDuckGo from this computer's address. If DuckDuckGo starts limiting them, the tool says so; wait a minute.
- While web search is on, llama-server only accepts browser requests from its own page (CORS). To let another site's page call the API, add `["--cors-origins", "https://that.site"]` to `extra_args`.
- llama-server won't offer tools beyond 127.0.0.1 without an API key unless it's told the network is trusted. So a `--docker` server, or `--lan --no-key`, also gets `--allow-unauthenticated-tools`. Whoever can reach the server can then run the two web tools too, and nothing else. With `--docker`, that is containers on this computer, because the tkoc firewall keeps the LAN out.

`tkoc llama serve <name>` keeps `serve.py`, `websearch.py` and the persona lines in `chat-template.jinja` current with this folder, so put your own changes in `config.json` and `persona.md`.

## From a Modelfile

`tkoc llama new <Modelfile>` (or the folder it's in) makes the server an Ollama Modelfile describes, without going through `ollama create`:

- **FROM** is the model: an Ollama model (`FROM verb`, `FROM hf.co/org/repo:Q4_K_M`), or a `.gguf` file, relative to the Modelfile. A `hf.co/...` model Ollama doesn't have is downloaded by llama-server on first start instead.
- **SYSTEM** becomes `persona.md`.
- **PARAMETER** `temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty` and `presence_penalty` become the sampling settings, and `num_ctx` the context size (`--ctx` overrides it).
- **The title** defaults to the Modelfile's folder (`personas/verb/Modelfile` → `verb`) or its name (`cripmac-sharp.Modelfile` → `cripmac-sharp`).
- What llama-server has no use for is listed as skipped, never dropped silently: `PARAMETER stop` and the rest, `TEMPLATE` (llama-server uses the model's own chat template), `ADAPTER`, `MESSAGE`.

The server's README remembers the Modelfile, so its rebuild command re-reads it. A rebuild keeps your `persona.md`, though, and says so when the Modelfile's SYSTEM has changed since: delete `persona.md` and rebuild to take the new one.

Ollama 0.40 and later keep their models in `manifests-v2/`; `tkoc llama` reads that and the older `manifests/`, so everything `ollama list` shows can be a MODEL or a FROM.

## Its own tools

`tkoc llama new <model> --mcp` gives the model ten tools of its own in the web page's chat, from `<agent>-mcp.py`: list, read, write and edit files, make folders, copy, move and delete, run a command, and move its sandbox. The file name is the tools' prefix, so `nova-mcp.py` gives `nova_read_file` and so on.

- **The sandbox** is `workspace/` in the server folder (`workspace.root` in `permissions.json`). File changes stay inside it whatever the rules say. Commands run in bubblewrap: they can read the whole computer but change only the sandbox, and `/run` (D-Bus, Docker, the ssh agent) is hidden. The sandbox can never contain the server folder, so the model can't edit its own rules.
- **`permissions.json`** decides each call. Its rules are checked top to bottom and the first match wins. `allow` runs the call. `deny` refuses it and the model is told which rule did. `ask` makes the model show you the request in the chat and repeat the call with `approved: true` after you say yes. It can't skip that question, because `approved` only counts for a call that has already asked.
- **It starts with everything on**, like the hand-made Elliot it comes from: reads anywhere, any command inside bubblewrap. Credential files and scans beyond this computer ask first. Narrow it by dropping tools from `tools`, flipping rules to `ask` or `deny`, or copying `_strictDenyList` into `denyCommandsContaining`. `./<agent>-mcp.py --check` validates the file and prints what the model is told.
- **The page asks before every tool call** as well, so don't "always allow" a tool whose asks you care about.
- **A new persona learns the tools**: the generated `persona.md` explains them and how to ask for approval. A persona you wrote yourself, or one a rebuild keeps, is left alone.
- **Only while local or keyed.** `serve.py` leaves these tools out when the server listens beyond this computer without an API key (`--docker`, `--lan --no-key`), since anyone reaching it could run them. llama-server's own built-in tools (`--tools`) aren't turned on: they act anywhere as you, outside the sandbox and the rules. Add them to `extra_args` yourself if you want them.
- **`--no-logging`** keeps tool calls out of `audit.jsonl`, and the server's output out of the journal once the model has loaded. The start-up stays, because no chat exists yet and it's the only way to see why a model won't load. An `audit.jsonl` from before is left where it is, and `new` and `serve` tell you how to delete it.

To add the tools to a server you already have, rebuild it: `tkoc llama new <model> -o <its folder> --force --mcp`. That keeps its persona, `permissions.json` and `mcp.json` if they're there, so the hand-made Elliot-style folders carry on as they are.

## In PyCharm

`--acp` (which brings `--mcp` with it) adds `<agent>-acp.py` and registers it in `~/.jetbrains/acp.json`, next to whatever agents are there already. The model then shows up in PyCharm's AI chat (and the other JetBrains IDEs'), under the server's name.

- It talks to the running server: `tkoc llama serve <name>` first. It never starts it itself.
- The sandbox is the project you have open. A project that contains the server folder is refused.
- Reading files in the project runs straight away. Everything else asks in PyCharm's own dialog, which is also what approves `ask` rules, every time, so the model can't approve itself.
- To remove it, delete its entry from `~/.jetbrains/acp.json`.

## In Odysseus (or any Docker container)

Containers reach this machine through Docker's bridges, so two things have to be true:

1. **The server listens beyond `127.0.0.1`.** Run `tkoc llama serve <name> --docker`. That needs no API key, because the tkoc firewall keeps the LAN out.
2. **The tkoc firewall lets Odysseus in on that port.** Run `tkoc odysseus on`, or `tkoc odysseus net on` for just the firewall half. It opens TCP from the Odysseus bridges only, to Ollama's 11434 and every port `tkoc llama ports` lists. Run it again after you add another `--docker` server.

Then, in Odysseus, go to **Settings → Add Models → Add Local Models** and enter `http://host.docker.internal:<port>/v1`. Use `host.docker.internal` rather than your LAN address, which can change.

**Context size:** Agent mode packs its instructions, tool definitions (Shell Access, Web Search…) and the chat history into every request. That's about 37,000 tokens, more than the default 32,768, so the server answers HTTP 400. Set `ctx_size` to 65536 in `config.json` and run `tkoc llama serve <name>`. A fresh request that size takes about 35 seconds just to read on the 3090; later turns in the same chat reuse what was already read. Chat mode sends far less.

**Thinking:** models that think before answering show "Waiting for first token" in Odysseus until the thinking ends, because Odysseus doesn't display it. Lower it with `"chat_template_kwargs": {"reasoning_effort": "low"}`, or turn it off with `{"enable_thinking": false}`, in `config.json`. The available options depend on the model's template.

Odysseus sends its own system prompt, so `persona.md` applies to Odysseus chats only where Odysseus sends none.

## On your local network

`tkoc llama serve <name> --lan` makes a server listen on every network interface, not just this computer. Other devices would then reach it at this machine's network address, which `serve` and `list` print, or at `http://<hostname>.local:<port>` on devices that support `.local` names.

- **API key**: `--lan` gives the server one, like `k7fq-2mzt-xh9c-wp3n`. The page still loads without it, but chatting needs it, and each browser asks for it once. Other apps send it as their API key.
- **Where the key lives**: in `config.json`, and `tkoc llama list` shows it.
- **Open access**: `--lan --no-key` skips the key, so anyone on the network can use the model.
- **Going back**: `--local` returns to this computer only and drops the key.

**The tkoc firewall blocks it.** Its input chain drops every incoming connection from other devices, so they can't reach the server until the policy allows that TCP port. tkoc has no switch for that. A test from this machine succeeds anyway, because traffic to your own address never leaves it.

The connection is plain HTTP, so treat the key as protection against casual use on your own network, not on networks you don't trust.

## Deleting one

`tkoc llama rm nova` (or `-rm`, or `remove`) shows what it will do and asks before it does it:

- **It stops the server** and takes its unit out of systemd, along with the start-at-login link.
- **It takes the agent out of PyCharm**, removing its entry from `~/.jetbrains/acp.json`.
- **It deletes the server folder**, with everything in it: `persona.md`, `audit.jsonl`, the `workspace/` sandbox, and any server folder copied inside it.

The model is never deleted, because other servers often share it. `rm` says which ones do. A sandbox that `permissions.json` places outside the folder also stays. The journal keeps the lines the server logged; it can't forget a single service's lines, so they go when the journal ages them out. `--yes` skips the question.

`rm` takes a server's whole folder name, title or path, never part of one. If a folder was deleted by hand, `tkoc llama list` names the units and PyCharm agents it left behind, and `rm` with its name clears them away.

## Persona

The server itself adds `persona.md` as the system prompt to any chat that doesn't bring its own, followed by today's date (`Today is Tuesday, November 17, 2026.`) so the model knows what "recent" means when it searches. That covers new chats on the web page and requests from other apps. A system prompt set in the page's settings, or sent by another app, replaces it for that chat.

After editing `persona.md`, run `tkoc llama serve <name>` to restart with it.

The default persona is `--persona` / `--persona-file`, or else the Modelfile's SYSTEM, the system prompt that came with the Ollama model, or a short generic one.

## What it fills in for you

- **Model files**: an Ollama name is turned into its blob paths, including the vision projector if the model has one. For a `.gguf` file, it finds an `mmproj` file sitting next to it.
- **Settings from the model itself**:
  - name, size, quantization and license, read from the GGUF metadata
  - the chat template
  - training context: capped at 32768 by default, `--ctx` changes it
  - whether the model thinks before answering
  - the recommended sampling settings stored in the file. If there are none, Ollama's parameters, or else common defaults.
- **Port**: the first free one from 8080 that no other server uses.
- **Idle sleep**: after 10 idle minutes the server unloads the model, which frees about 20 GB of VRAM for the 27B model. The next message loads it again in about 3 seconds. Change it with `sleep_after_idle_minutes` in `config.json`, or set it to `null` to keep the model loaded.

## llama.cpp itself

llama.cpp here is the official CUDA build, installed in your home folder by `tkoc llama update`. It replaces Fedora's `llama-cpp` package, which only supported AMD GPUs.

```bash
tkoc llama update                  # update to the newest stable release (v1.0.0 = build b12359 when this was written)
tkoc llama update --nightly        # or the newest nightly build
tkoc llama update --list           # builds you have; * marks the one in use
tkoc llama update --use b12359     # roll back to a build you still have
```

- Builds go in `~/.local/opt/llama.cpp/<build>/`.
- `llama-server` and the other `llama-*` tools in `~/.local/bin` link to whichever build is current.
- It picks the CUDA version your NVIDIA driver supports and checks each download against its published SHA-256.
- It only switches to a new build after that build has shown it can see the GPU, and it keeps the last 3 builds.
- It never needs sudo. dnf doesn't manage it, so run it whenever you want a newer llama.cpp.

After updating, restart your servers with `tkoc llama serve <name>`.

`serve.py` uses the first llama-server it finds that can use a GPU, which is this build. If it ever goes missing, `serve.py` falls back to the one Ollama ships in `/usr/local/lib/ollama`, with Ollama's CUDA backend.

On the RTX 3090 the 27B Qwen model generates about 41 tokens per second. It reads prompts at about 400 tokens per second when they're short and about 1,100 when they're long.

## Options for `new`

```
TITLE (2nd word)     what to call it: the folder, the API model name, the PyCharm agent, and "You are TITLE"
                     in the default persona. Quote it if it has spaces. --title or --name work too
--model MODEL        the same as giving MODEL first
--persona TEXT       system prompt text
--persona-file FILE  read the system prompt from a file
--port N             port to serve on
--ctx N|auto         context size; auto = the most that fits in VRAM
-o, --out DIR        make the folder somewhere else
--force              rebuild an existing folder; keeps persona.md, the name, the port and your settings
--serve              start it once it's made
--open               start it and open it in your browser
--at-login           start it now and at every login
--docker             let Docker containers on this computer (Odysseus) use it too
--lan [--no-key]     serve it to your local network too (with an API key unless --no-key)
--web-serve, --web   let its chat search the web (the default; turns it back on in a rebuild)
--no-web             leave out web search
--no-logging         keep chats out of the journal (only the start-up is logged) and tool calls out of audit.jsonl
                     (`serve` takes it too; --logging undoes it)
--mcp                its own sandboxed file and shell tools, checked against permissions.json
--acp                an agent in PyCharm's AI chat; implies --mcp
--all                --mcp --acp --web-serve --no-logging --serve --open (add --no-web to leave web search out)
```

To remove a server: `tkoc llama stop <name>`, then delete its folder.
