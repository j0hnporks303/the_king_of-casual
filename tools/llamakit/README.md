# tkoc llama (llamakit)

Turns any local model into a llama-server you open in your browser, with its own settings and persona, and lets it search the web with DuckDuckGo.

```bash
tkoc llama list                                   # models on this machine, and your servers with their addresses
tkoc llama new huihui --serve --open              # make a server for an Ollama model, start it, open it
tkoc llama new ~/Downloads/Some-Model-Q4_K_M.gguf --name Nova --persona "You are Nova. Be brief." --serve
tkoc llama new ggml-org/gemma-3-4b-it-GGUF:Q4_K_M # Hugging Face; downloads the first time it starts

tkoc llama serve nova --open                      # start (or restart) a server and open its page
tkoc llama serve nova --at-login                  # ...and start it every time you log in
tkoc llama serve nova --docker                    # also let Docker containers here (Odysseus) use it
tkoc llama serve nova --lan                       # also serve it to your local network, with an API key
tkoc llama serve nova --local                     # back to this computer only
tkoc llama serve nova --web                       # let its chat search the web (DuckDuckGo); --no-web stops it
tkoc llama stop nova                              # stop it (and stop starting it at login)
tkoc llama update                                 # install or update llama.cpp's CUDA build
```

Server names can be shortened to any unique part (`tkoc llama serve huihui`). `tkoc llama` with nothing after it is `tkoc llama list`.

This folder is the tool: `llamakit.py`, the `serve.py` and `websearch.py` every server gets a copy of, and `update-llama-cpp.py`. `tkoc llama` runs `llamakit.py` through `tools/llama.sh`, which refuses to run as root, because your servers are your own systemd user services. The standalone `llamakit` command, a link in `~/.local/bin`, is the same tool under its own name.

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

## Persona

The server itself adds `persona.md` as the system prompt to any chat that doesn't bring its own, followed by today's date (`Today is Tuesday, November 17, 2026.`) so the model knows what "recent" means when it searches. That covers new chats on the web page and requests from other apps. A system prompt set in the page's settings, or sent by another app, replaces it for that chat.

After editing `persona.md`, run `tkoc llama serve <name>` to restart with it.

The default persona is the system prompt that came with the Ollama model, or `--persona` / `--persona-file`, or a short generic one.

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
--name NAME          folder name, API model name, and "You are NAME" in the default persona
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
--no-web             leave out web search
```

To remove a server: `tkoc llama stop <name>`, then delete its folder.
