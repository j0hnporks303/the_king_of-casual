#!/usr/bin/env python3
"""tkoc llama (tools/llamakit): web search, the flags serve.py builds, folder upgrades, and the
model's own tools (--mcp) and PyCharm agent (--acp).

Nothing here touches the network, a GPU, systemd or your real server folders (or ~/.jetbrains).
"""

import contextlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import selectors
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


PROJECT = Path(__file__).resolve().parents[1]
KIT = PROJECT / "tools/llamakit"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


websearch = load("websearch", KIT / "websearch.py")
serve = load("serve", KIT / "serve.py")
os.environ.setdefault("LLAMAKIT_MODELS", tempfile.mkdtemp(prefix="llamakit-test-"))
llamakit = load("llamakit", KIT / "llamakit.py")

DDG_HTML = """<html><body><div id="links" class="results">
<div class="result results_links result--ad"><div class="links_main">
  <h2 class="result__title"><a class="result__a" href="https://duckduckgo.com/y.js?ad=1">Buy now</a></h2>
  <a class="result__snippet" href="#">An ad</a></div></div>
<div class="result results_links results_links_deep web-result"><div class="links_main">
  <h2 class="result__title"><a rel="nofollow" class="result__a" href="https://example.org/a">First <b>result</b></a></h2>
  <a class="result__snippet" href="https://example.org/a">It&#x27;s the <b>first</b> one.</a></div></div>
<div class="result results_links web-result"><div class="links_main">
  <h2 class="result__title"><a class="result__a"
     href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.net%2Fb%3Fx%3D1&amp;rut=abc">Second</a></h2>
  <a class="result__snippet" href="#">Two</a></div></div>
</div></body></html>"""

DDG_LITE = """<table><tr><td>1.&nbsp;</td><td>
<a rel="nofollow" href="https://example.com/lite" class='result-link'>Lite result</a></td></tr>
<tr><td>&nbsp;</td><td class='result-snippet'>Lite <b>snippet</b></td></tr></table>"""


def rpc(*messages) -> list[dict]:
    """Run websearch.py as llama-server does, one JSON-RPC message a line, and return its replies."""
    lines = "".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages)
    out = subprocess.run([sys.executable, "-I", str(KIT / "websearch.py")], input=lines,
                         capture_output=True, text=True, timeout=30, check=True).stdout
    return [json.loads(line) for line in out.splitlines()]


class McpTests(unittest.TestCase):
    def test_handshake_lists_both_tools(self):
        replies = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                      {"jsonrpc": "2.0", "method": "notifications/initialized"},
                      {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                      {"jsonrpc": "2.0", "id": 3, "method": "ping"})
        self.assertEqual([r["id"] for r in replies], [1, 2, 3], "a notification must get no reply")
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", replies[0]["result"]["capabilities"])
        tools = {t["name"]: t for t in replies[1]["result"]["tools"]}
        self.assertEqual(set(tools), {"search", "fetch"})
        self.assertEqual(tools["search"]["inputSchema"]["required"], ["query"])
        self.assertEqual(tools["fetch"]["inputSchema"]["required"], ["url"])
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools.values()))

    def test_unknown_versions_methods_and_garbage_get_errors_not_crashes(self):
        replies = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}},
                      {"jsonrpc": "2.0", "id": 2, "method": "resources/list"},
                      "this is not json",
                      {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope"}},
                      {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                       "params": {"name": "search", "arguments": {"query": "x", "bogus": 1}}},
                      {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search", "arguments": {}}})
        self.assertEqual(replies[0]["result"]["protocolVersion"], websearch.PROTOCOL_VERSIONS[0])
        self.assertEqual(replies[1]["error"]["code"], -32601)
        self.assertEqual(replies[2]["error"]["code"], -32700)
        for reply in replies[3:]:
            self.assertTrue(reply["result"]["isError"], reply)

    def test_a_tool_call_that_is_refused_reports_why(self):
        reply = rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                     "params": {"name": "fetch", "arguments": {"url": "http://127.0.0.1:11434/api/tags"}}})[0]
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("local or private", reply["result"]["content"][0]["text"])


class SearchTests(unittest.TestCase):
    def test_html_results_skip_ads_and_unwrap_redirects(self):
        results = websearch.parse_results(DDG_HTML)
        self.assertEqual([r["url"] for r in results], ["https://example.org/a", "https://example.net/b?x=1"])
        self.assertEqual(results[0]["title"], "First result")
        self.assertEqual(results[0]["snippet"], "It's the first one.")

    def test_lite_results(self):
        self.assertEqual(websearch.parse_results(DDG_LITE),
                         [{"title": "Lite result", "url": "https://example.com/lite", "snippet": "Lite snippet"}])

    def test_search_formats_results_and_falls_back_to_lite(self):
        calls = []

        def fake_request(url, data=None, accept=None):
            calls.append((url, data))
            if "html.duckduckgo" in url:
                return 202, {}, b"<html>anomaly</html>", url
            return 200, {"content-type": "text/html; charset=utf-8"}, DDG_LITE.encode(), url

        real = websearch.http_request
        websearch.http_request = fake_request
        try:
            text = websearch.search("  local   llm ", time_range="week")
        finally:
            websearch.http_request = real
        self.assertEqual([c[0] for c in calls], list(websearch.ENDPOINTS))
        self.assertEqual(calls[0][1], {"q": "local llm", "kl": "wt-wt", "df": "w"})
        self.assertIn("'local llm', past week", text)
        self.assertIn("1. Lite result\n   https://example.com/lite\n   Lite snippet", text)

    def test_search_rejects_bad_input(self):
        for kwargs in ({"query": "   "}, {"query": "x", "time_range": "decade"}):
            with self.assertRaises(websearch.ToolError):
                websearch.search(**kwargs)


class AddressGuardTests(unittest.TestCase):
    def test_local_private_and_odd_addresses_are_refused(self):
        for host in ("127.0.0.1", "localhost", "10.1.2.3", "192.168.1.1", "172.17.0.1", "169.254.169.254",
                     "100.64.0.1", "0.0.0.0", "::1", "fe80::1", "fd00::1", "::ffff:127.0.0.1", "224.0.0.1"):
            with self.subTest(host=host), self.assertRaises(websearch.ToolError):
                websearch.public_address(host, 80)

    def test_public_addresses_pass(self):
        self.assertEqual(websearch.public_address("93.184.215.14", 443), "93.184.215.14")
        self.assertEqual(websearch.public_address("2606:4700::1111", 443), "2606:4700::1111")

    def test_only_plain_web_addresses_are_read(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "gopher://example.com",
                    "https://user:pw@example.com/", "http:///nohost"):
            with self.subTest(url=url), self.assertRaises(websearch.ToolError):
                websearch.http_request(url)


class PageTextTests(unittest.TestCase):
    FILLER = "<p>" + "Real content that matters. " * 30 + "</p>"

    def test_head_without_its_end_tag_does_not_hide_the_body(self):
        title, text = websearch.page_text(
            b"<html><head><title>T</title><style>x{}</style><body><h2>Hi</h2><p>one<p>two"
            b"<ul><li>a</li><li>b</li></ul><table><tr><td>x<td>y</table>" + self.FILLER.encode(), "text/html")
        self.assertEqual(title, "T")
        self.assertTrue(text.startswith("## Hi\n\none\ntwo\n\n- a\n- b\n\nx | y"), text[:80])

    def test_menus_hidden_parts_and_scripts_are_left_out(self):
        page = (f"<body><nav>Site menu</nav><div class='vector-dropdown'><ul><li>Deutsch</li></ul></div>"
                f"<div role=navigation>Crumbs</div><div hidden>Secret</div><script>var x=1</script>"
                f"<form><h1>Article</h1>{self.FILLER}</form><footer>Footer</footer></body>")
        _, text = websearch.page_text(page.encode(), "text/html; charset=utf-8")
        self.assertTrue(text.startswith("# Article"), text[:60])
        for gone in ("Site menu", "Deutsch", "Crumbs", "Secret", "var x", "Footer"):
            self.assertNotIn(gone, text)

    def test_a_single_main_region_is_preferred(self):
        page = f"<body><div>Header junk</div><main><h1>Main</h1>{self.FILLER}</main><div>Trailing junk</div></body>"
        _, text = websearch.page_text(page.encode(), "text/html")
        self.assertTrue(text.startswith("# Main") and "junk" not in text, text[:60])

    def test_a_page_that_is_all_chrome_still_says_something(self):
        _, text = websearch.page_text(b"<body><nav>Only a menu here</nav></body>", "text/html")
        self.assertIn("Only a menu here", text)

    def test_text_passes_through_and_binary_is_refused(self):
        self.assertEqual(websearch.page_text(b'{"a": 1}', "application/json")[1], '{"a": 1}')
        self.assertEqual(websearch.page_text("caf\xe9".encode("latin-1"), "text/plain; charset=latin-1")[1], "caf\xe9")
        with self.assertRaises(websearch.ToolError):
            websearch.page_text(b"%PDF-1.7", "application/pdf")

    def test_fetch_pages_through_long_text(self):
        body = ("<html><body><main>" + "".join(f"<p>Paragraph {n} " + "x" * 80 + "</p>" for n in range(200))
                + "</main></body></html>").encode()
        real = websearch.http_request
        websearch.http_request = lambda url, data=None, accept=None: (200, {"content-type": "text/html"}, body, url)
        try:
            first = websearch.fetch("example.com/long", max_chars=1000)
            second = websearch.fetch("https://example.com/long", max_chars=1000, start=1000)
        finally:
            websearch.http_request = real
        self.assertIn("Page: https://example.com/long", first)
        self.assertIn("Call web_fetch with start=1000", first)
        self.assertIn("Showing characters 1000-2000", second)


class ServeArgsTests(unittest.TestCase):
    HELP = ("--chat-template-file --chat-template-kwargs --mcp-servers-json --mcp-servers-config "
            "--allow-unauthenticated-tools")

    def args(self, **cfg):
        base = {"name": "t", "alias": "t", "hf_repo": "org/repo", "port": 8090, "host": "127.0.0.1"}
        return serve.build_args({**base, **cfg}, self.HELP)

    def test_web_search_runs_websearch_py_as_an_mcp_server(self):
        args = self.args(web_search=True)
        servers = json.loads(args[args.index("--mcp-servers-json") + 1])["mcpServers"]
        self.assertEqual(list(servers), ["web"], "the tools must come out as web_search and web_fetch")
        self.assertEqual(servers["web"]["args"], ["-I", str(KIT / "websearch.py")])
        self.assertNotIn("--allow-unauthenticated-tools", args)

    def test_off_or_missing_adds_nothing(self):
        for cfg in ({}, {"web_search": False}):
            self.assertNotIn("--mcp-servers-json", self.args(**cfg))

    def test_beyond_loopback_without_a_key_needs_the_trusted_network_flag(self):
        self.assertIn("--allow-unauthenticated-tools", self.args(web_search=True, host="0.0.0.0"))
        self.assertNotIn("--allow-unauthenticated-tools", self.args(web_search=True, host="0.0.0.0", api_key="k"))
        self.assertNotIn("--allow-unauthenticated-tools", self.args(host="0.0.0.0"))

    def test_an_older_llama_server_skips_it(self):
        args = serve.build_args({"name": "t", "alias": "t", "hf_repo": "o/r", "port": 1, "web_search": True}, "")
        self.assertNotIn("--mcp-servers-json", args)

    def test_secrets_leave_the_command_line_only_where_the_server_can_take_them(self):
        args = self.args(api_key="KEY", chat_template_kwargs={"a": 1})
        self.assertEqual(serve.off_command_line(args, self.HELP), (args, {}))
        both = "(env: LLAMA_API_KEY) (env: LLAMA_ARG_CHAT_TEMPLATE_KWARGS)"
        left, env = serve.off_command_line(args, both)
        self.assertEqual(env, {"LLAMA_API_KEY": "KEY", "LLAMA_ARG_CHAT_TEMPLATE_KWARGS": '{"a": 1}'})
        self.assertEqual(left, self.args())

    def test_config_json_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            llamakit.write_config(Path(tmp), {"api_key": "KEY"})
            self.assertEqual(Path(tmp, "config.json").stat().st_mode & 0o777, 0o600)

    def test_no_logging_refuses_flags_that_write_chats(self):
        for flag in ("--log-file", "--log-prompts-dir=/x", "--slot-save-path"):
            self.args(extra_args=[flag])
            with self.assertRaises(SystemExit):
                self.args(no_logging=True, extra_args=[flag])

    FAKE_SERVER = ('#!/bin/sh\ncase "$1" in --list-devices) echo "Available devices:";; --help) ;; *)\n'
                   '  echo "loading model"; echo "LOAD-ERR file=$LLAMA_ARG_LOG_FILE" >&2\n'
                   '  [ -n "$CRASH" ] && exit 3\n'
                   '  echo "srv server_on_li: listening on http://127.0.0.1:8090"\n'
                   '  echo CHAT-OUT; echo CHAT-ERR >&2\n'
                   '  [ -n "$LINGER" ] && exec sleep 30;;\nesac\nexit 0\n')

    def fake_folder(self, tmp: str, **cfg) -> Path:
        fake = Path(tmp, "fake-server")
        fake.write_text(self.FAKE_SERVER)
        fake.chmod(0o755)
        Path(tmp, "serve.py").write_bytes((KIT / "serve.py").read_bytes())
        Path(tmp, "config.json").write_text(json.dumps({
            "name": "t", "alias": "t", "hf_repo": "o/r", "port": 8090, "llama_server": str(fake), **cfg}))
        return Path(tmp, "serve.py")

    def test_no_logging_keeps_the_start_up_and_drops_everything_after(self):
        for off in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                script = self.fake_folder(tmp, no_logging=off, env={"LLAMA_ARG_LOG_FILE": "/x"})
                run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                shown = run.stdout + run.stderr
                self.assertIn("loading model", shown, "the start-up must be readable either way")
                self.assertIn("listening on", shown)
                for text in ("CHAT-OUT", "CHAT-ERR"):
                    self.assertEqual(text in shown, not off, text)
                self.assertIn("LOAD-ERR file=" + ("" if off else "/x") + "\n", shown)

    def test_no_logging_still_shows_why_a_model_did_not_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = self.fake_folder(tmp, no_logging=True, env={"CRASH": "1"})
            run = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 3, "systemd must see the failure")
            self.assertIn("LOAD-ERR", run.stderr)

    def test_no_logging_stops_cleanly_when_systemd_stops_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = self.fake_folder(tmp, no_logging=True, env={"LINGER": "1"})
            run = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   text=True)
            self.addCleanup(run.stderr.close)
            for line in run.stderr:
                if "nothing more from llama-server is kept" in line:
                    break
            run.terminate()
            self.assertEqual(run.wait(timeout=10), 0, "a stop isn't a failure")

    def test_own_tools_run_from_mcp_json_only_where_a_key_or_loopback_guards_them(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(io.StringIO()) as warned:
            mcp = Path(tmp, "mcp.json")
            mcp.write_text('{"mcpServers": {}}')
            with mock.patch.object(serve, "MCP_JSON", mcp):
                local = self.args(mcp=True)
                self.assertEqual(local[local.index("--mcp-servers-config") + 1], str(mcp))
                self.assertIn("--mcp-servers-config", self.args(mcp=True, host="0.0.0.0", api_key="k"))
                for open_to_all in ({"host": "0.0.0.0"}, {"host": "0.0.0.0", "web_search": True}):
                    args = self.args(mcp=True, **open_to_all)
                    self.assertNotIn("--mcp-servers-config", args, "anyone reaching it could run a shell")
                own = ["--mcp-servers-config", "/elsewhere.json"]
                self.assertEqual(self.args(mcp=True, extra_args=own).count("--mcp-servers-config"), 1)
                mcp.unlink()
                self.assertNotIn("--mcp-servers-config", self.args(mcp=True))
            self.assertNotIn("--mcp-servers-config", self.args())
        self.assertIn("own tools are off", warned.getvalue())

    def test_open_web_search_never_unlocks_tools_from_extra_args(self):
        for extra in (["--tools", "exec_shell_command"], ["--mcp-servers-config=/x.json"], ["--ui-mcp-proxy"]):
            with contextlib.redirect_stderr(io.StringIO()):
                args = self.args(web_search=True, host="0.0.0.0", extra_args=extra)
            self.assertNotIn("--allow-unauthenticated-tools", args)


class FolderUpgradeTests(unittest.TestCase):
    def test_serve_refreshes_kit_files_and_the_persona_wrapper_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "serve.py").write_text("# an older serve.py\n")
            body = "{{ messages[0].content }}\n"
            (folder / "chat-template.jinja").write_text(llamakit.OLD_PERSONA_WRAPPERS[0] + body)
            changed = llamakit.refresh_kit_files(folder)
            self.assertEqual(changed, ["serve.py", "websearch.py", "chat-template.jinja"])
            self.assertEqual((folder / "chat-template.jinja").read_text(), llamakit.PERSONA_WRAPPER + body)
            self.assertEqual((folder / "websearch.py").read_bytes(), (KIT / "websearch.py").read_bytes())
            self.assertTrue(os.access(folder / "websearch.py", os.X_OK))
            self.assertEqual(llamakit.refresh_kit_files(folder), [])

    def test_a_template_without_a_known_wrapper_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "chat-template.jinja").write_text("hand-made template\n")
            llamakit.refresh_kit_files(folder)
            self.assertEqual((folder / "chat-template.jinja").read_text(), "hand-made template\n")

    def test_the_wrapper_adds_the_date_only_where_it_adds_the_persona(self):
        wrapper = llamakit.PERSONA_WRAPPER
        self.assertIn("strftime_now is defined", wrapper)
        self.assertIn("messages[0].role != 'system'", wrapper)
        self.assertLess(wrapper.index("messages[0].role != 'system'"), wrapper.index("strftime_now("))

    def test_readme_explains_web_search_either_way(self):
        cfg = {"name": "T", "alias": "t", "model": "/m.gguf", "hf_repo": None, "port": 8090, "ctx_size": 4096,
               "model_info": {"source": "file"}}
        self.assertIn("web_search", llamakit.readme({**cfg, "web_search": True}, Path("/x/t"), "llama-t.service", True))
        self.assertIn("--web", llamakit.readme({**cfg, "web_search": False}, Path("/x/t"), "llama-t.service", True))


def tool_folder(tmp: str, no_logging: bool = False, acp: bool = False) -> Path:
    """A server folder with the model's own tools, named nova, as `new --mcp` leaves it."""
    folder = Path(tmp, "nova")
    folder.mkdir()
    cfg = {"name": "nova", "alias": "nova", "port": 8090, "host": "127.0.0.1", "mcp": True, "acp": acp,
           "agent": "nova", "no_logging": no_logging, "web_search": False}
    llamakit.write_config(folder, cfg)
    llamakit.install_tools(folder, cfg)
    llamakit.refresh_kit_files(folder)
    return folder


def mcp_calls(folder: Path, *calls: tuple[str, dict]) -> list[dict]:
    """Run <agent>-mcp.py as llama-server does and return each tools/call result."""
    messages = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}]
    messages += [{"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": name, "arguments": args}}
                 for n, (name, args) in enumerate(calls, 1)]
    out = subprocess.run([sys.executable, "-I", str(folder / "nova-mcp.py")], capture_output=True, text=True,
                         input="".join(json.dumps(m) + "\n" for m in messages), timeout=30, check=True).stdout
    return [json.loads(line)["result"] for line in out.splitlines()][1:]


def text_of(result: dict) -> str:
    return "\n".join(c["text"] for c in result["content"])


class AgentToolTests(unittest.TestCase):
    def test_names_come_from_the_model_and_fit_tool_names(self):
        for name, agent in (("Huihui-Qwen3.8-27B-abliterated", "huihui"), ("elliot", "elliot"),
                            ("inkling-2-mini-cyber", "inkling"), ("3b", "agent"), ("Nova", "nova")):
            self.assertEqual(llamakit.agent_name(name), agent)

    def test_install_writes_rules_a_sandbox_and_mcp_json_and_keeps_your_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = tool_folder(tmp)
            perms = json.loads((folder / "permissions.json").read_text())
            self.assertEqual(perms["workspace"]["root"], str(folder / "workspace"))
            self.assertEqual(perms["persona"]["name"], "Nova")
            self.assertTrue((folder / "workspace").is_dir())
            entry = json.loads((folder / "mcp.json").read_text())["mcpServers"]["nova"]
            self.assertEqual(entry["args"], ["-I", str(folder / "nova-mcp.py")])
            self.assertTrue(os.access(folder / "nova-mcp.py", os.X_OK))
            self.assertFalse((folder / "nova-acp.py").exists(), "only --acp brings the editor agent")

            (folder / "permissions.json").write_text('{"edited": true}')
            servers = {"mcpServers": {"other": {"command": "x"}}}
            (folder / "mcp.json").write_text(json.dumps(servers))
            self.assertEqual(llamakit.install_tools(folder, {"agent": "nova", "alias": "nova", "name": "nova"}),
                             "kept the existing one")
            self.assertEqual((folder / "permissions.json").read_text(), '{"edited": true}')
            self.assertEqual(set(json.loads((folder / "mcp.json").read_text())["mcpServers"]), {"other", "nova"})

    def test_check_validates_and_shows_the_tools_by_the_files_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = tool_folder(tmp)
            self.assertIsNone(llamakit.check_tools(folder, {"agent": "nova"}))
            out = subprocess.run([sys.executable, "-I", str(folder / "nova-mcp.py"), "--check"],
                                 capture_output=True, text=True, check=True).stdout
            self.assertIn("--- nova_run_command ---", out)
            perms = json.loads((folder / "permissions.json").read_text())
            perms["workspace"]["root"] = str(folder)  # a sandbox holding its own rules
            (folder / "permissions.json").write_text(json.dumps(perms))
            self.assertIn("can't change its own rules", llamakit.check_tools(folder, {"agent": "nova"}))

    def test_file_changes_stay_in_the_sandbox_and_every_call_is_audited(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = tool_folder(tmp)
            inside, outside = mcp_calls(folder, ("write_file", {"path": "a.txt", "content": "hi", "reason": "t"}),
                                        ("write_file", {"path": str(Path(tmp, "b.txt")), "content": "no"}))
            self.assertFalse(inside["isError"], text_of(inside))
            self.assertEqual((folder / "workspace/a.txt").read_text(), "hi")
            self.assertTrue(outside["isError"])
            self.assertFalse(Path(tmp, "b.txt").exists())
            log = [json.loads(line) for line in (folder / "audit.jsonl").read_text().splitlines()]
            self.assertEqual([e["decision"] for e in log], ["allow", "deny"])
            self.assertEqual((folder / "audit.jsonl").stat().st_mode & 0o777, 0o600)

    def test_no_logging_leaves_no_audit_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = tool_folder(tmp, no_logging=True)
            [result] = mcp_calls(folder, ("write_file", {"path": "a.txt", "content": "hi"}))
            self.assertFalse(result["isError"], text_of(result))
            self.assertFalse((folder / "audit.jsonl").exists())

    def test_ask_rules_cannot_be_approved_before_they_ask(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = tool_folder(tmp)
            (folder / "workspace/id.pem").write_text("SECRET")
            call = ("read_file", {"path": "id.pem", "approved": True})
            first, second = mcp_calls(folder, call, call)
            self.assertIn("Nova wants to: read", text_of(first))
            self.assertNotIn("SECRET", text_of(first), "approved: true on the first call must not skip the question")
            self.assertEqual(text_of(second), "SECRET")


class AcpRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = Path(self.tmp.name, "jetbrains/acp.json")
        patcher = mock.patch.object(llamakit, "ACP_REGISTRY", self.registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {"name": "nova", "agent": "nova"}

    def test_it_adds_itself_beside_other_agents_once(self):
        self.registry.parent.mkdir()
        mine = {"default_mcp_settings": {"use_idea_mcp": False}, "agent_servers": {"Other": {"command": "o"}}}
        self.registry.write_text(json.dumps(mine))
        folder = Path(self.tmp.name, "nova")
        self.assertEqual(llamakit.register_acp(folder, self.cfg), "Nova")
        data = json.loads(self.registry.read_text())
        self.assertEqual(data["default_mcp_settings"], mine["default_mcp_settings"])
        self.assertEqual(data["agent_servers"]["Other"], {"command": "o"})
        self.assertEqual(data["agent_servers"]["Nova"]["args"], ["-I", str(folder / "nova-acp.py")])
        before = self.registry.read_text()
        self.assertEqual(llamakit.register_acp(folder, self.cfg), "Nova")
        self.assertEqual(self.registry.read_text(), before)
        self.assertEqual(llamakit.acp_name(folder, self.cfg), "Nova")

    def test_a_hand_made_entry_for_the_same_script_keeps_its_name(self):
        folder = Path(self.tmp.name, "elliot")
        self.registry.parent.mkdir()
        self.registry.write_text(json.dumps({"agent_servers": {"Elliot the Ops": {
            "command": "/usr/bin/python3", "args": ["-I", str(folder / "elliot-acp.py")], "env": {"X": "1"}}}}))
        name = llamakit.register_acp(folder, {"name": "elliot", "agent": "elliot"})
        self.assertEqual(name, "Elliot the Ops")
        entry = json.loads(self.registry.read_text())["agent_servers"][name]
        self.assertEqual(entry["env"], {"X": "1", "LLAMAKIT_PROG": llamakit.PROG})

    def test_another_server_with_the_same_name_gets_its_folder_added(self):
        llamakit.register_acp(Path(self.tmp.name, "a/nova"), self.cfg)
        self.assertEqual(llamakit.register_acp(Path(self.tmp.name, "b/nova-2"), self.cfg), "Nova (nova-2)")

    def test_a_broken_registry_is_left_alone(self):
        self.registry.parent.mkdir()
        self.registry.write_text("{not json")
        with self.assertRaises(llamakit.ModelError):
            llamakit.register_acp(Path(self.tmp.name, "nova"), self.cfg)
        self.assertEqual(self.registry.read_text(), "{not json")


class NewFlagTests(unittest.TestCase):
    def test_all_is_every_extra_and_still_takes_no_web(self):
        args = llamakit.parse_args(["new", "m", "--all"])
        for flag in ("mcp", "acp", "no_logging", "serve", "open", "web"):
            self.assertTrue(getattr(args, flag), flag)
        self.assertFalse(llamakit.parse_args(["new", "m", "--all", "--no-web"]).web)

    def test_web_serve_and_web_are_the_same_flag(self):
        self.assertTrue(llamakit.parse_args(["new", "m", "--web-serve"]).web)
        self.assertTrue(llamakit.parse_args(["new", "m", "--web"]).web)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            llamakit.parse_args(["new", "m", "--web-serve", "--no-web"])


def tiny_gguf(path: Path):
    """The smallest file read_gguf accepts: no tensors, no metadata."""
    path.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, 0))


class FolderCase(unittest.TestCase):
    """A throwaway place for `new` to build in, with a fake llama-server, no systemd, no ~/.jetbrains."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        fake = root / "fake-llama-server"
        fake.write_text('#!/bin/sh\n[ "$1" = --list-devices ] && echo "Available devices:"\nexit 0\n')
        fake.chmod(0o755)
        self.model = root / "Nova-7B-Q4_K_M.gguf"
        tiny_gguf(self.model)
        self.folder = root / "servers/nova"
        for patcher in (mock.patch.object(llamakit, "ACP_REGISTRY", root / "acp.json"),
                        mock.patch.object(llamakit, "server_state", lambda folder: ("stopped", False)),
                        mock.patch.dict(os.environ, {"LLAMA_SERVER": str(fake)})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def new(self, *flags: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(llamakit.cmd_new(llamakit.parse_args(
                ["new", str(self.model), "-o", str(self.folder), "--port", "8199", *flags])), 0)
        return out.getvalue()


class NewFolderTests(FolderCase):
    def test_mcp_acp_and_no_logging_make_the_whole_kit(self):
        out = self.new("--name", "Nova", "--mcp", "--acp", "--no-logging")
        f = self.folder
        for name in ("nova-mcp.py", "nova-acp.py", "permissions.json", "mcp.json", "persona.md", "serve.py"):
            self.assertTrue((f / name).exists(), name)
        cfg = json.loads((f / "config.json").read_text())
        self.assertEqual((cfg["mcp"], cfg["acp"], cfg["agent"], cfg["no_logging"]), (True, True, "nova", True))
        self.assertIn("nova_edit_file", (f / "persona.md").read_text())
        readme = (f / "README.md").read_text()
        self.assertIn("## In PyCharm", readme)
        self.assertIn('registered as "Nova"', readme)
        self.assertIn("so nothing records the calls", readme)
        self.assertIn('"Nova" in', out)
        self.assertNotIn("problem", out)
        self.assertIn("Nova", json.loads(Path(self.tmp.name, "acp.json").read_text())["agent_servers"])

        (f / "persona.md").write_text("Mine.\n")
        self.new("--force")
        cfg = json.loads((f / "config.json").read_text())
        self.assertTrue(cfg["mcp"] and cfg["acp"], "a rebuild keeps the extras")
        self.assertEqual((f / "persona.md").read_text(), "Mine.\n")

    def test_acp_alone_brings_the_tools_it_runs(self):
        self.new("--acp")
        cfg = json.loads((self.folder / "config.json").read_text())
        self.assertTrue(cfg["mcp"])
        self.assertTrue((self.folder / f"{cfg['agent']}-mcp.py").exists())

    def test_a_plain_folder_has_none_of_it(self):
        self.new()
        cfg = json.loads((self.folder / "config.json").read_text())
        self.assertFalse(cfg["mcp"] or cfg["acp"])
        self.assertFalse((self.folder / "permissions.json").exists())
        self.assertIn("--force --mcp", (self.folder / "README.md").read_text())


class ModelfileFolderTests(FolderCase):
    """`new` from an Ollama Modelfile, with a title."""

    def run_new(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = llamakit.cmd_new(llamakit.parse_args(["new", *argv, "--port", "8199"]))
        return code, out.getvalue()

    def modelfile(self, system: str = "You are Verb.") -> Path:
        here = Path(self.tmp.name, "personas/verb")
        here.mkdir(parents=True, exist_ok=True)
        tiny_gguf(here / "Verb-1B-Q4_K_M.gguf")
        path = here / "Modelfile"
        path.write_text(f'FROM ./Verb-1B-Q4_K_M.gguf\nPARAMETER temperature 0.7\nPARAMETER num_ctx 4096\n'
                        f'PARAMETER stop "User:"\nSYSTEM """\n{system}\n"""\n')
        return path

    def test_a_modelfile_brings_its_model_persona_settings_and_title(self):
        path = self.modelfile()
        code, out = self.run_new(str(path), "-o", str(self.folder))
        self.assertEqual(code, 0)
        cfg = json.loads((self.folder / "config.json").read_text())
        self.assertEqual((cfg["name"], cfg["ctx_size"]), ("verb", 4096))
        self.assertEqual(cfg["sampling"]["temperature"], 0.7)
        self.assertEqual(cfg["model"], str(path.parent / "Verb-1B-Q4_K_M.gguf"))
        self.assertEqual((self.folder / "persona.md").read_text(), "You are Verb.\n")
        self.assertIn("skipped   PARAMETER stop", out)
        self.assertIn(f'new "{path}" -o', (self.folder / "README.md").read_text(), "a rebuild re-reads the Modelfile")

    def test_a_title_names_the_folder_the_api_model_and_the_persona(self):
        self.run_new(str(self.model), "Spaghetti Monster")
        folder = llamakit.SERVERS / "spaghetti-monster"
        self.addCleanup(shutil.rmtree, folder, True)
        cfg = json.loads((folder / "config.json").read_text())
        self.assertEqual((cfg["name"], cfg["alias"]), ("Spaghetti Monster", "spaghetti-monster"))
        self.assertIn("You are Spaghetti Monster", (folder / "persona.md").read_text())

    def test_a_rebuild_keeps_your_persona_and_says_when_the_modelfile_changed(self):
        path = self.modelfile()
        self.run_new(str(path), "-o", str(self.folder))
        self.modelfile("You are Verb, louder.")
        code, out = self.run_new(str(path), "-o", str(self.folder), "--force")
        self.assertEqual((self.folder / "persona.md").read_text(), "You are Verb.\n")
        self.assertIn("SYSTEM prompt differs; delete persona.md", out)

    def test_no_model_shows_what_can_go_there(self):
        with mock.patch.object(llamakit, "ollama_models", lambda: {"verb:latest": None}):
            code, out = self.run_new()
        self.assertEqual(code, 2)
        self.assertIn("new ./Modelfile", out)
        self.assertIn('new verb "Spaghetti Monster"', out)
        self.assertIn("Ollama models here: verb", out)


class ModelfileTests(unittest.TestCase):
    def test_parse_reads_quotes_blocks_comments_and_crlf(self):
        text = ('# a comment\r\nfrom  hf.co/org/Repo-GGUF:Q4\r\n\r\nPARAMETER temperature 0.5\n'
                'PARAMETER stop "say \\"stop\\""\nSYSTEM"""\nLine one\n  Line "two"\n"""\nLICENSE """MIT"""\n'
                'template {{ .Prompt }}\n')
        self.assertEqual(llamakit.parse_modelfile(text), [
            ("from", "hf.co/org/Repo-GGUF:Q4"), ("parameter", "temperature 0.5"), ("parameter", 'stop say "stop"'),
            ("system", '\nLine one\n  Line "two"\n'), ("license", "MIT"), ("template", "{{ .Prompt }}")])
        with self.assertRaises(llamakit.ModelError):
            llamakit.parse_modelfile('FROM x\nSYSTEM """never closed\n')

    def test_titles_come_from_where_the_modelfile_is(self):
        for path, title in (("/p/verb/Modelfile", "verb"), ("/p/cripmac-sharp.Modelfile", "cripmac-sharp"),
                            ("/p/saferead/Modelfile.qwen", "qwen"), ("/p/x/notes.txt", "notes")):
            self.assertEqual(llamakit.modelfile_title(Path(path)), title)

    def test_it_tells_a_modelfile_from_a_gguf_and_from_other_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            gguf, modelfile, other = Path(tmp, "m.gguf"), Path(tmp, "anything"), Path(tmp, "notes.txt")
            tiny_gguf(gguf)
            modelfile.write_text("# mine\nFROM ./m.gguf\n")
            other.write_text("nothing to run here\n")
            self.assertEqual([llamakit.is_modelfile(p) for p in (gguf, modelfile, other)], [False, True, False])
            Path(tmp, "Modelfile").write_text("FROM ./m.gguf\nSYSTEM hi\n")
            src = llamakit.resolve(tmp)
            self.assertEqual((src.title, src.system, src.model), (Path(tmp).name, "hi", str(gguf)))

    def test_from_an_ollama_name_that_isnt_there_says_how_to_get_it(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(llamakit, "ollama_models", dict):
            Path(tmp, "Modelfile").write_text("FROM cripMac:latest\n")
            with self.assertRaisesRegex(llamakit.ModelError, "ollama pull cripMac:latest"):
                llamakit.resolve(str(Path(tmp, "Modelfile")))
            Path(tmp, "Modelfile").write_text("FROM hf.co/org/Repo-GGUF:Q4_K_M\n")
            self.assertEqual(llamakit.resolve(str(Path(tmp, "Modelfile"))).hf_repo, "org/Repo-GGUF:Q4_K_M")


def ollama_store(root: Path, layout: str = "manifests-v2") -> Path:
    """An Ollama store holding verb:latest (a tiny GGUF with a system prompt and num_ctx), as Ollama 0.40 keeps it."""
    blobs = root / "blobs"
    blobs.mkdir(parents=True)

    def blob(data: bytes) -> str:
        digest = "sha256:" + __import__("hashlib").sha256(data).hexdigest()
        (blobs / digest.replace(":", "-")).write_bytes(data)
        return digest

    model = blob(b"GGUF" + struct.pack("<IQQ", 3, 0, 0))
    layers = [{"mediaType": "application/vnd.ollama.image.model", "digest": model},
              {"mediaType": "application/vnd.ollama.image.system", "digest": blob(b"You are Verb.")},
              {"mediaType": "application/vnd.ollama.image.params", "digest": blob(b'{"num_ctx": 8192, "top_p": 0.9}')}]
    manifest = blob(json.dumps({"schemaVersion": 2, "layers": layers}).encode())
    host = "ollama.com" if layout == "manifests-v2" else "registry.ollama.ai"
    where = root / layout / host / "library/verb/latest"
    where.parent.mkdir(parents=True)
    if layout == "manifests-v2":
        where.symlink_to(os.path.relpath(blobs / manifest.replace(":", "-"), where.parent))
    else:
        where.write_bytes((blobs / manifest.replace(":", "-")).read_bytes())
    return root


class OllamaStoreTests(unittest.TestCase):
    def test_both_manifest_layouts_are_read(self):
        for layout in ("manifests-v2", "manifests"):
            with tempfile.TemporaryDirectory() as tmp:
                store = ollama_store(Path(tmp), layout)
                with mock.patch.object(llamakit, "ollama_stores", lambda: [store]):
                    self.assertEqual(list(llamakit.ollama_models()), ["verb:latest"], layout)
                    src = llamakit.resolve("VERB")
                    self.assertEqual((src.name, src.system, src.params["num_ctx"]), ("verb", "You are Verb.", 8192))

    def test_a_word_in_the_models_folder_name_does_not_match_every_file(self):
        self.assertEqual(llamakit.search_name(llamakit.MODELS / "lmstudio/x/Tiny-Q4.gguf"), "lmstudio/x/tiny-q4.gguf")


class NewWordsTests(unittest.TestCase):
    """`new MODEL [TITLE]`, read the way people actually type it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        store = ollama_store(self.dir / "ollama")
        (self.dir / "Modelfile").write_text("FROM verb\n")
        for patcher in (mock.patch.object(llamakit, "ollama_stores", lambda: [store]),
                        mock.patch.object(llamakit, "SEARCH_DIRS", [self.dir / "models"])):
            patcher.start()
            self.addCleanup(patcher.stop)
        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)

    def words(self, *argv: str) -> tuple[str, str | None]:
        src, title = llamakit.choose_source(llamakit.parse_args(["new", *argv]))
        return src.ref, title

    def test_model_then_title_or_the_other_way_round(self):
        self.assertEqual(self.words("verb", "Spaghetti Monster"), ("verb:latest", "Spaghetti Monster"))
        self.assertEqual(self.words("Spaghetti Monster", "verb"), ("verb:latest", "Spaghetti Monster"))
        self.assertEqual(self.words("verb", "Modelfile"), (str(self.dir / "Modelfile"), "verb"),
                         "a file on disk is the model, even second")

    def test_the_flags_and_the_word_model_work_too(self):
        self.assertEqual(self.words("model", "verb"), ("verb:latest", None))
        self.assertEqual(self.words("--model", "verb", "Zed"), ("verb:latest", "Zed"))
        self.assertEqual(self.words("verb", "--title", "Zed"), ("verb:latest", "Zed"))
        self.assertEqual(self.words("verb", "--name", "Zed"), ("verb:latest", "Zed"))
        self.assertEqual(llamakit.choose_source(llamakit.parse_args(["new"])), (None, None))

    def test_unclear_words_are_refused_not_guessed(self):
        for argv in (("verb", "Zed", "--title", "Q"), ("nothing", "here")):
            with self.assertRaises(llamakit.ModelError):
                self.words(*argv)
        with self.assertRaisesRegex(llamakit.NoMatch, "Ollama models here: verb"):
            self.words("spaghetti")


class ServeSafetyTests(unittest.TestCase):
    """What went wrong with verb: a nested copy of archy, a full GPU, and no reason given."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.servers, self.units = self.root / "servers", self.root / "systemd"
        self.units.mkdir()
        for patcher in (mock.patch.object(llamakit, "SERVERS", self.servers),
                        mock.patch.object(llamakit, "SYSTEMD_USER", self.units)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def server(self, where: str, unit: str) -> Path:
        folder = self.servers / where
        folder.mkdir(parents=True)
        llamakit.write_config(folder, {"name": folder.name, "sleep_after_idle_minutes": 10})
        (folder / unit).write_text("[Service]\n")
        return folder

    def test_a_bare_name_means_the_server_not_a_folder_where_you_stand(self):
        verb = self.server("verb", "llama-verb.service")
        nested = self.server("verb/verb", "llama-archy.service")
        cwd = os.getcwd()
        os.chdir(verb)
        self.addCleanup(os.chdir, cwd)
        self.assertEqual(llamakit.find_server("verb"), verb)
        self.assertEqual(llamakit.find_server("./verb"), nested, "a path still means that path")

    def test_a_copied_folder_cannot_take_over_the_originals_unit(self):
        archy = self.server("archy", "llama-archy.service")
        copy = self.server("verb/verb", "llama-archy.service")
        link = self.units / "llama-archy.service"
        link.symlink_to(archy / "llama-archy.service")
        with self.assertRaisesRegex(llamakit.ModelError, "probably a copy"):
            llamakit.free_unit_link(copy, copy / "llama-archy.service")
        self.assertEqual(os.readlink(link), str(archy / "llama-archy.service"))

        link.unlink()
        link.symlink_to(copy / "llama-archy.service")  # what happened on Dec 3
        self.assertTrue(llamakit.free_unit_link(archy, archy / "llama-archy.service"), "the real one takes it back")
        self.assertFalse(link.is_symlink())

    def test_a_link_to_a_folder_that_is_gone_is_replaced_and_ours_is_kept(self):
        archy = self.server("archy", "llama-archy.service")
        link = self.units / "llama-archy.service"
        link.symlink_to(self.root / "deleted/llama-archy.service")
        self.assertTrue(llamakit.free_unit_link(archy, archy / "llama-archy.service"))
        link.symlink_to(archy / "llama-archy.service")
        self.assertFalse(llamakit.free_unit_link(archy, archy / "llama-archy.service"))

    def test_a_full_gpu_names_who_holds_it_and_how_to_free_it(self):
        verb = self.server("verb", "llama-verb.service")
        model = verb / "model.gguf"
        with open(model, "wb") as f:
            f.truncate(2 * 2**30)  # 2 GiB, sparse
        cfg = {"model": str(model), "gpu_layers": "auto"}
        owners = {1: ("elliot", "stop it with `llamakit stop elliot`"), 2: ("kwin_wayland", None), 3: ("verb", "x")}
        with mock.patch.object(llamakit, "gpu_owner", owners.get):
            with mock.patch.object(llamakit, "gpu_users", lambda: (1600, [(1, 21600), (2, 236)])):
                note = llamakit.gpu_crowded(verb, cfg)
                self.assertIn("elliot is using 21.1 GB; stop it with `llamakit stop elliot`", note)
                self.assertNotIn("kwin", note, "only model servers are worth naming")
                self.assertIsNone(llamakit.gpu_crowded(verb, {**cfg, "gpu_layers": 0}), "meant for the CPU")
            with mock.patch.object(llamakit, "gpu_users", lambda: (1600, [(1, 21600), (3, 1000)])):
                self.assertIsNone(llamakit.gpu_crowded(verb, cfg), "its own old process makes room on restart")
            with mock.patch.object(llamakit, "gpu_users", lambda: (None, [])):
                self.assertIsNone(llamakit.gpu_crowded(verb, cfg), "no nvidia-smi: just try")


class RmTests(unittest.TestCase):
    """`rm`: everything a server put anywhere goes, the model and other servers' things stay."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.servers, self.units = self.root / "servers", self.root / "systemd"
        self.acp = self.root / "acp.json"
        (self.units / "default.target.wants").mkdir(parents=True)
        self.model = self.root / "models/shared.gguf"
        self.model.parent.mkdir()
        self.model.write_bytes(b"GGUF")
        self.calls = []

        def systemctl(*args, check=True):
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        for patcher in (mock.patch.object(llamakit, "SERVERS", self.servers),
                        mock.patch.object(llamakit, "SYSTEMD_USER", self.units),
                        mock.patch.object(llamakit, "ACP_REGISTRY", self.acp),
                        mock.patch.object(llamakit, "systemctl", systemctl),
                        mock.patch.object(llamakit, "journal_lines", lambda unit: 0)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def server(self, where: str, title: str | None = None, linked: bool = True, agent: str | None = None) -> Path:
        folder = self.servers / where
        folder.mkdir(parents=True)
        unit = f"llama-{folder.name}.service"
        llamakit.write_config(folder, {"name": title or folder.name, "model": str(self.model)})
        (folder / unit).write_text("[Service]\n")
        if linked:
            (self.units / unit).symlink_to(folder / unit)
        if agent:
            data = json.loads(self.acp.read_text()) if self.acp.exists() else {"agent_servers": {}}
            data["agent_servers"][agent] = {"command": "python3", "args": ["-I", str(folder / f"{where}-acp.py")]}
            self.acp.write_text(json.dumps(data))
        return folder

    def rm(self, *argv: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = llamakit.cmd_rm(llamakit.parse_args(["rm", *argv]))
        return code, out.getvalue()

    def agents(self) -> set:
        return set(json.loads(self.acp.read_text())["agent_servers"])

    def test_it_removes_the_folder_its_unit_and_its_agent_and_keeps_the_model(self):
        verb = self.server("verb", agent="Verb")
        self.server("elliot", agent="Elliot")
        (self.units / "default.target.wants/llama-verb.service").symlink_to(verb / "llama-verb.service")
        sandbox = verb / "workspace/made-read-only"
        sandbox.mkdir(parents=True)
        (sandbox / "notes.txt").write_text("x")
        sandbox.chmod(0o500)
        (verb / "audit.jsonl").write_text("{}\n{}\n")
        code, out = self.rm("verb", "--yes")
        self.assertEqual(code, 0, out)
        self.assertFalse(verb.exists())
        self.assertFalse((self.units / "llama-verb.service").is_symlink())
        self.assertFalse((self.units / "default.target.wants/llama-verb.service").is_symlink())
        self.assertIn(("stop", "llama-verb.service"), self.calls)
        self.assertEqual(self.agents(), {"Elliot"}, "only its own PyCharm agent goes")
        self.assertTrue(self.model.exists(), "the model is never deleted")
        self.assertTrue((self.units / "llama-elliot.service").is_symlink())
        self.assertIn("2 logged tool calls", out)
        self.assertIn("elliot uses it too", out)

    def test_only_a_whole_name_title_or_path_deletes(self):
        verb = self.server("verb")
        monster = self.server("spaghetti-monster", title="Spaghetti Monster")
        with self.assertRaisesRegex(llamakit.ModelError, "Did you mean verb"):
            self.rm("ver", "--yes")
        self.assertTrue(verb.exists())
        self.assertEqual(llamakit.find_removal("Spaghetti Monster").folder, monster)
        self.assertEqual(llamakit.find_removal("spaghetti monster").folder, monster)
        self.assertEqual(llamakit.find_removal(str(verb)).folder, verb)
        with self.assertRaisesRegex(llamakit.ModelError, "isn't a server folder"):
            llamakit.find_removal(str(self.servers))
        with self.assertRaisesRegex(llamakit.ModelError, "won't delete"):
            llamakit.write_config(self.servers, {"name": "oops"})
            (self.servers / "llama-oops.service").write_text("")
            llamakit.find_removal(str(self.servers))

    def test_a_server_inside_it_goes_too_but_another_servers_unit_stays(self):
        self.server("archy", linked=False)
        verb = self.server("verb")
        copy = verb / "verb"
        shutil.copytree(self.servers / "archy", copy)
        (self.units / "llama-archy.service").symlink_to(copy / "llama-archy.service")  # Dec 3
        removal = llamakit.find_removal("verb")
        self.assertEqual(sorted(removal.units), ["llama-archy.service", "llama-verb.service"])
        self.assertTrue(any("another server" in line for line in llamakit.describe_removal(removal)))

        (self.units / "llama-archy.service").unlink()
        (self.units / "llama-archy.service").symlink_to(self.servers / "archy/llama-archy.service")
        self.assertEqual(llamakit.find_removal("verb").units, ["llama-verb.service"],
                         "the real archy's unit is archy's")

    def test_it_asks_and_no_means_nothing_happens(self):
        verb = self.server("verb")
        with mock.patch.object(sys.stdin, "isatty", lambda: True), mock.patch("builtins.input", lambda _: "n"):
            code, out = self.rm("verb")
        self.assertEqual(code, 1)
        self.assertIn("Nothing deleted", out)
        self.assertTrue(verb.exists())
        self.assertEqual([c for c in self.calls if c[0] != "show"], [], "not even stopped")
        with mock.patch.object(sys.stdin, "isatty", lambda: False):
            with self.assertRaisesRegex(llamakit.ModelError, "--yes"):
                self.rm("verb")
        self.assertTrue(verb.exists())

    def test_what_a_folder_deleted_by_hand_left_behind(self):
        gone = self.server("verb", agent="Verb")
        shutil.rmtree(gone)  # what `rm -rf verb` does
        archy = self.server("archy", linked=False)
        (self.units / "llama-archy.service").symlink_to(self.root / "deleted/llama-archy.service")
        left = llamakit.leftovers()
        self.assertEqual([(r.name, r.units, r.agents) for r in left], [("verb", ["llama-verb.service"], ["Verb"])],
                         "archy's stale link isn't a leftover: archy is there, and serve re-points it")
        code, out = self.rm("verb", "--yes")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.units / "llama-verb.service").is_symlink())
        self.assertEqual(self.agents(), set())
        self.assertEqual(llamakit.leftovers(), [])
        self.assertTrue(archy.exists())

    def test_rm_is_also_spelled_dash_rm_and_remove(self):
        for word in ("rm", "-rm", "--rm", "remove"):
            args = llamakit.parse_args([word, "verb", "-y"])
            self.assertEqual((args.command, args.names, args.yes), ("rm", ["verb"], True), word)


class FakeLlamaServer(http.server.BaseHTTPRequestHandler):
    """Answers the first chat request with a tool call and every later one with text."""
    bodies: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeLlamaServer.bodies.append(body)
        if len(FakeLlamaServer.bodies) == 1:
            call = {"index": 0, "id": "c1", "function": {"name": "nova_write_file", "arguments": json.dumps(
                {"path": "hello.txt", "content": "hi", "reason": "asked to"})}}
            chunks = [{"choices": [{"delta": {"tool_calls": [call]}}]},
                      {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}]
        else:
            chunks = [{"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]}]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *args):
        pass


class AcpTests(unittest.TestCase):
    @staticmethod
    def stop(agent: subprocess.Popen):
        agent.stdin.close()  # end of input: the agent cancels its sessions and exits
        try:
            agent.wait(timeout=10)
        except subprocess.TimeoutExpired:
            agent.kill()
            agent.wait()
        agent.stdout.close()

    def test_a_tool_call_waits_for_the_editors_dialog_and_runs_in_the_project(self):
        FakeLlamaServer.bodies = []
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLlamaServer)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            folder = tool_folder(tmp, acp=True)
            cfg = json.loads((folder / "config.json").read_text())
            llamakit.write_config(folder, {**cfg, "port": httpd.server_address[1]})
            (folder / "persona.md").write_text("You are Nova.\n")
            project = Path(tmp, "project")
            project.mkdir()
            agent = subprocess.Popen([sys.executable, "-I", str(folder / "nova-acp.py")], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.addCleanup(self.stop, agent)
            lines = selectors.DefaultSelector()
            self.addCleanup(lines.close)
            lines.register(agent.stdout, selectors.EVENT_READ)

            def send(message):
                agent.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                agent.stdin.flush()

            def until(test):
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if lines.select(timeout=1):
                        message = json.loads(agent.stdout.readline())
                        if test(message):
                            return message
                self.fail("the agent stopped answering")

            send({"id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
            self.assertEqual(until(lambda m: m.get("id") == 1)["result"]["agentInfo"]["name"], "nova")
            send({"id": 2, "method": "session/new", "params": {"cwd": str(project), "mcpServers": []}})
            session = until(lambda m: m.get("id") == 2)["result"]["sessionId"]
            send({"id": 3, "method": "session/prompt",
                  "params": {"sessionId": session, "prompt": [{"type": "text", "text": "write hello.txt"}]}})
            ask = until(lambda m: m.get("method") == "session/request_permission")
            self.assertFalse((project / "hello.txt").exists(), "nothing runs before the dialog says yes")
            send({"id": ask["id"], "result": {"outcome": {"outcome": "selected", "optionId": "once"}}})
            self.assertEqual(until(lambda m: m.get("id") == 3)["result"]["stopReason"], "end_turn")
            self.assertEqual((project / "hello.txt").read_text(), "hi")
        tools = [t["function"] for t in FakeLlamaServer.bodies[0]["tools"]]
        self.assertIn("nova_write_file", [t["name"] for t in tools])
        self.assertTrue(all("approved" not in t["parameters"]["properties"] for t in tools),
                        "in the editor only the dialog approves")
        self.assertIn("YOU ARE INSIDE THE USER'S EDITOR", FakeLlamaServer.bodies[0]["messages"][0]["content"])
        result = FakeLlamaServer.bodies[1]["messages"][-1]
        self.assertEqual(result["role"], "tool")
        self.assertIn(f"[ok] wrote 2 chars to {project}/hello.txt", result["content"])


if __name__ == "__main__":
    unittest.main()
