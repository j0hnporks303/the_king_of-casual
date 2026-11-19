#!/usr/bin/env python3
"""tkoc llama (tools/llamakit): web search, the flags serve.py builds, and folder upgrades.

Nothing here touches the network, a GPU, systemd or your real server folders.
"""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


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
    HELP = "--chat-template-file --chat-template-kwargs --mcp-servers-json --allow-unauthenticated-tools"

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


if __name__ == "__main__":
    unittest.main()
