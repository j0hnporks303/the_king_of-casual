#!/usr/bin/env python3
"""Web search for a llama-server: DuckDuckGo search and page reading, as an MCP server.

llama-server runs this itself when "web_search" is on in config.json (serve.py passes it
with --mcp-servers-json), and its web page offers the model two tools:

  web_search   search DuckDuckGo: titles, addresses and snippets
  web_fetch    read a web page as plain text (public addresses only)

It speaks MCP over stdin/stdout, needs nothing beyond Python, and never reads or writes
files. Try it by hand:

  ./websearch.py --search "llama.cpp release notes"
  ./websearch.py --search "fedora 45" --time week
  ./websearch.py --fetch https://example.com
"""
from __future__ import annotations

import datetime
import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import sys
import urllib.parse
from html.parser import HTMLParser

VERSION = "1.0.0"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")  # newest first
TIMEOUT = 15                  # seconds, per connection
MAX_DOWNLOAD = 4_000_000      # bytes read from any one response
MAX_REDIRECTS = 5
DEFAULT_RESULTS, MAX_RESULTS = 8, 20
DEFAULT_CHARS, MAX_CHARS = 20_000, 100_000
TIME_RANGES = {"day": "d", "week": "w", "month": "m", "year": "y"}
# DuckDuckGo turns away clients that don't look like a browser.
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
ENDPOINTS = ("https://html.duckduckgo.com/html/", "https://lite.duckduckgo.com/lite/")


class ToolError(Exception):
    """A failure to report to the model as the tool's result."""


def today() -> str:
    return datetime.date.today().isoformat()


# ---------- HTTP, to public addresses only ----------

def public_address(host: str, port: int) -> str:
    """The first address `host` resolves to, if every address it resolves to is public.

    Refusing loopback, private, link-local and the like keeps the model (or a page it reads)
    from steering requests at this computer or the local network: Ollama, the router, a NAS.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as err:
        raise ToolError(f"can't resolve {host}: {err.strerror or err}") from None
    addresses = []
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not address.is_global or address.is_multicast:
            raise ToolError(f"{host} is at {address}, a local or private address; only public sites can be read")
        addresses.append(str(address))
    if not addresses:
        raise ToolError(f"{host} has no address")
    return addresses[0]


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects to an address checked in advance, so DNS can't change the answer in between."""

    def __init__(self, host, address, **kw):
        super().__init__(host, **kw)
        self._address = address

    def connect(self):
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, address, **kw):
        super().__init__(host, context=ssl.create_default_context(), **kw)
        self._address = address

    def connect(self):
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def http_request(url: str, data: dict | None = None, accept: str = "text/html,*/*;q=0.8") -> tuple[int, dict, bytes, str]:
    """(status, headers, body, final url) for a GET, or a form POST when `data` is given.
    Follows redirects, checking every hop."""
    method = "POST" if data is not None else "GET"
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    for _ in range(MAX_REDIRECTS + 1):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ToolError(f"only http and https addresses can be read, not {url!r}")
        if parts.username or parts.password:
            raise ToolError("addresses with a user name or password aren't read")
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            raise ToolError(f"bad port in {url!r}") from None
        address = public_address(parts.hostname, port)
        kind = _PinnedHTTPS if parts.scheme == "https" else _PinnedHTTP
        conn = kind(parts.hostname, address, port=port, timeout=TIMEOUT)
        path = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
        headers = {"User-Agent": USER_AGENT, "Accept": accept, "Accept-Language": "en-US,en;q=0.7",
                   "Accept-Encoding": "identity"}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            payload = resp.read(MAX_DOWNLOAD)
            status, got = resp.status, {k.lower(): v for k, v in resp.getheaders()}
        except ssl.SSLError as err:
            raise ToolError(f"secure connection to {parts.hostname} failed: {err.reason or err}") from None
        except (OSError, http.client.HTTPException) as err:
            raise ToolError(f"couldn't reach {parts.hostname}: {err}") from None
        finally:
            conn.close()
        if status in (301, 302, 303, 307, 308) and got.get("location"):
            url = urllib.parse.urljoin(url, got["location"])
            if status == 303 or (status in (301, 302) and method == "POST"):
                method, body = "GET", None
            continue
        return status, got, payload, url
    raise ToolError(f"too many redirects from {url}")


def decode(payload: bytes, content_type: str) -> str:
    charset = re.search(r"charset=[\"']?([\w.:-]+)", content_type or "", re.I)
    if not charset:
        charset = re.search(rb"<meta[^>]+charset=[\"']?([\w.:-]+)", payload[:4096], re.I)
    name = charset.group(1) if charset else "utf-8"
    name = name.decode("ascii", "replace") if isinstance(name, bytes) else name
    try:
        return payload.decode(name, "replace")
    except LookupError:
        return payload.decode("utf-8", "replace")


# ---------- DuckDuckGo ----------

def unwrap(href: str) -> str:
    """DuckDuckGo sometimes links through its own redirect (/l/?uddg=<real address>)."""
    href = html.unescape(href)
    if href.startswith("//"):
        href = "https:" + href
    parts = urllib.parse.urlsplit(href)
    if parts.path.startswith("/l/") and "duckduckgo.com" in (parts.hostname or "duckduckgo.com"):
        target = urllib.parse.parse_qs(parts.query).get("uddg")
        if target:
            return target[0]
    return href


class _ResultParser(HTMLParser):
    """Results from html.duckduckgo.com (div.result) or lite.duckduckgo.com (a.result-link)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict] = []
        self._field = None       # "title" or "snippet" while inside one
        self._depth = 0
        self._ad = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "div" and "result" in classes:
            self._ad = "result--ad" in classes
        if self._field:
            self._depth += 1
            return
        if tag == "a" and ("result__a" in classes or "result-link" in classes):
            if self._ad:
                return
            self.results.append({"title": "", "url": unwrap(a.get("href") or ""), "snippet": ""})
            self._field, self._depth = "title", 1
        elif ("result__snippet" in classes or "result-snippet" in classes) and self.results:
            self._field, self._depth = "snippet", 1

    def handle_endtag(self, tag):
        if self._field:
            self._depth -= 1
            if self._depth <= 0:
                self._field = None

    def handle_data(self, data):
        if self._field:
            self.results[-1][self._field] += data


def parse_results(page: str) -> list[dict]:
    parser = _ResultParser()
    parser.feed(page)
    found, seen = [], set()
    for r in parser.results:
        r = {k: " ".join(v.split()) for k, v in r.items()}
        if r["url"].startswith("http") and r["url"] not in seen and "duckduckgo.com/y.js" not in r["url"]:
            seen.add(r["url"])
            found.append(r)
    return found


def search(query: str, max_results: int = DEFAULT_RESULTS, time_range: str = "any") -> str:
    query = " ".join(str(query or "").split())
    if not query:
        raise ToolError("the search needs a query")
    count = max(1, min(int(max_results or DEFAULT_RESULTS), MAX_RESULTS))
    form = {"q": query, "kl": "wt-wt"}
    if time_range and time_range != "any":
        if time_range not in TIME_RANGES:
            raise ToolError(f"time_range is one of: any, {', '.join(TIME_RANGES)}")
        form["df"] = TIME_RANGES[time_range]

    problem = None
    for endpoint in ENDPOINTS:
        try:
            status, headers, payload, _ = http_request(endpoint, form)
        except ToolError as err:
            problem = str(err)
            continue
        page = decode(payload, headers.get("content-type", ""))
        results = parse_results(page) if status == 200 else []
        if results:
            lines = [f"DuckDuckGo results for {query!r}"
                     + (f", past {time_range}" if time_range not in (None, "", "any") else "")
                     + f" (searched {today()}):", ""]
            for n, r in enumerate(results[:count], 1):
                lines.append(f"{n}. {r['title'] or r['url']}")
                lines.append(f"   {r['url']}")
                if r["snippet"]:
                    lines.append(f"   {r['snippet']}")
            lines += ["", "Read a page with web_fetch for more than the snippet."]
            return "\n".join(lines)
        if status == 200 and re.search(r"No (?:more )?results\.?|No results found", page, re.I) \
                and "anomaly" not in page.lower():
            return f"DuckDuckGo found nothing for {query!r}. Try fewer or different words."
        problem = (f"DuckDuckGo answered HTTP {status}" if status != 200 else
                   "DuckDuckGo sent a page with no results it could read")
    raise ToolError(f"{problem}. It may be limiting searches from this address; wait a minute and try again.")


# ---------- reading a page ----------

NEVER_TEXT = {"script", "style", "noscript", "template", "svg", "canvas", "iframe", "object", "select"}
# Menus, banners and the like, by tag or by ARIA role; left out unless nothing else is left.
CHROME = {"nav", "footer", "aside", "button", "dialog"}
CHROME_ROLES = {"navigation", "menu", "menubar", "banner", "contentinfo", "complementary", "search",
                "dialog", "alertdialog", "tooltip"}
# ...or by a class or id word that almost always means a menu, a sidebar or a banner.
CHROME_NAMES = re.compile(r"(?:^|[-_\s])(?:dropdown|navbox|navbar|sidebar|breadcrumbs?|cookies?|consent|newsletter|"
                          r"share|social|skip-?link)(?:[-_\s]|$)", re.I)
BLOCK = {"p", "div", "section", "article", "main", "header", "br", "hr", "tr", "table", "ul", "ol",
         "dl", "dt", "dd", "pre", "blockquote", "figure", "figcaption", "address", "details", "summary"}
VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
# Tags whose end tag may be left out, so their nesting can't be counted to find where they end.
OPTIONAL_END = {"p", "li", "dt", "dd", "tr", "td", "th", "option", "optgroup", "thead", "tbody", "tfoot",
                "colgroup", "rb", "rt", "rp"}


class _TextParser(HTMLParser):
    """A web page as readable text: headings, paragraphs, list items and table rows.

    Elements are followed by tag name and nesting depth while they're open: those to leave out,
    and <main> (or role="main") and <article>, whose spans page_text can keep on their own when a
    page marks its content that way."""

    def __init__(self, skip_chrome: bool):
        super().__init__(convert_charrefs=True)
        self.title, self.parts, self.skip_chrome = "", [], skip_chrome
        self.regions: dict[str, list[tuple[int, int]]] = {"main": [], "article": []}  # spans of self.parts
        self._open: list[list] = []  # [kind, tag, depth, first part]; kind is "skip", "main" or "article"
        self._in_title, self._in_head, self._pre = False, False, 0

    def _kind(self, tag: str, attrs: dict) -> str | None:
        if tag in NEVER_TEXT:
            return "skip"
        if self.skip_chrome and tag not in OPTIONAL_END:
            if tag in CHROME or attrs.get("role") in CHROME_ROLES or "hidden" in attrs \
                    or attrs.get("aria-hidden") == "true" \
                    or CHROME_NAMES.search(f"{attrs.get('class') or ''} {attrs.get('id') or ''}"):
                return "skip"
        if tag == "main" or attrs.get("role") == "main":
            return "main"
        return "article" if tag == "article" else None

    def _skipping(self) -> bool:
        return self._in_head or any(region[0] == "skip" for region in self._open)

    def _close_finished(self):
        for region in [r for r in self._open if r[2] <= 0]:
            self._open.remove(region)
            if region[0] != "skip":
                self.regions[region[0]].append((region[3], len(self.parts)))

    def _newline(self, prefix=""):
        self.parts.append("\n" + prefix)

    def close(self):
        super().close()
        for kind, _, _, first in self._open:
            if kind != "skip":
                self.regions[kind].append((first, len(self.parts)))
        self._open = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag in ("head", "body"):
            self._in_head = tag == "head"  # </head> is optional, so <body> ends it too
        if tag not in VOID:
            for region in self._open:
                if region[1] == tag:
                    region[2] += 1
            kind = self._kind(tag, attrs)
            if kind:
                self._open.append([kind, tag, 1, len(self.parts)])
        if self._skipping():
            return
        if tag == "pre":
            self._pre += 1
        if re.fullmatch(r"h[1-6]", tag):
            self._newline("\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self._newline("- ")
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag in BLOCK:
            self._newline()

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag == "head":
            self._in_head = False
        if not self._skipping():
            if tag == "pre":
                self._pre = max(0, self._pre - 1)
            if re.fullmatch(r"h[1-6]", tag) or tag in BLOCK:
                self._newline()
        for region in self._open:
            if region[1] == tag:
                region[2] -= 1
        self._close_finished()

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skipping():
            self.parts.append(data if self._pre else re.sub(r"\s+", " ", data))

    def text(self, first: int = 0, end: int | None = None) -> str:
        lines = [line.strip() for line in "".join(self.parts[first:end]).splitlines()]
        out, blank = [], False
        for line in lines:
            if not line.strip("-#| "):  # empty, or a bullet or heading mark with nothing after it
                blank = bool(out)
                continue
            if blank:
                out.append("")
            out.append(line.strip(" |") if line.startswith("|") else line)
            blank = False
        return "\n".join(out)


def page_text(payload: bytes, content_type: str) -> tuple[str, str]:
    """(title, text) of a response."""
    kind = (content_type or "").split(";")[0].strip().lower()
    raw = decode(payload, content_type)
    if kind in ("text/html", "application/xhtml+xml") or (not kind and re.search(r"<html|<body", raw[:2000], re.I)):
        for skip_chrome in (True, False):
            parser = _TextParser(skip_chrome)
            parser.feed(raw)
            parser.close()
            text = parser.text()
            # A page that marks its own content once (one <main>, or else one <article>) is read from
            # there, which leaves out site menus that aren't in <nav>, like Wikipedia's language list.
            for kind in ("main", "article"):
                spans = parser.regions[kind]
                focused = parser.text(*spans[0]) if len(spans) == 1 else ""
                if len(focused) >= 500:
                    text = focused
                    break
            if len(text) >= 200:
                break
        return " ".join(parser.title.split()), text
    if kind.startswith("text/") or kind.endswith(("json", "xml", "javascript")) or not kind:
        return "", raw.strip()
    raise ToolError(f"that address is a {kind} file, not a page that can be read as text")


def fetch(url: str, max_chars: int = DEFAULT_CHARS, start: int = 0) -> str:
    url = str(url or "").strip()
    if not url:
        raise ToolError("web_fetch needs a url")
    if "://" not in url:
        url = "https://" + url
    max_chars = max(500, min(int(max_chars or DEFAULT_CHARS), MAX_CHARS))
    start = max(0, int(start or 0))
    status, headers, payload, final = http_request(url)
    if status >= 400:
        raise ToolError(f"{final} answered HTTP {status}")
    title, text = page_text(payload, headers.get("content-type", ""))
    if not text:
        return f"{final} has no readable text (it may need JavaScript to show anything)."
    piece = text[start:start + max_chars]
    if not piece:
        return f"{final} has only {len(text)} characters of text; start={start} is past the end."
    head = [f"Page: {final}"] + ([f"Title: {title}"] if title else []) + [f"Fetched: {today()}"]
    if start or start + max_chars < len(text):
        head.append(f"Showing characters {start}-{start + len(piece)} of {len(text)}.")
    note = ""
    if start + max_chars < len(text):
        note = f"\n\n[The page continues. Call web_fetch with start={start + len(piece)} to read on.]"
    if len(payload) >= MAX_DOWNLOAD:
        note += f"\n\n[Only the first {MAX_DOWNLOAD // 1_000_000} MB of the page was downloaded.]"
    return "\n".join(head) + "\n\n" + piece + note


# ---------- MCP over stdio ----------

TOOLS = [
    {
        "name": "search",
        "description": ("Search the web with DuckDuckGo. Use it for current events, anything after your "
                        "training data, and facts you aren't sure of. Returns titles, addresses and short "
                        "snippets; read the most promising pages with web_fetch before answering, and cite "
                        "the addresses you used."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to search for, as you'd type it into a search engine."},
                "max_results": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS,
                                "description": f"How many results to return (default {DEFAULT_RESULTS})."},
                "time_range": {"type": "string", "enum": ["any", *TIME_RANGES],
                               "description": "Only results from the past day, week, month or year (default any)."},
            },
            "required": ["query"],
        },
        "annotations": {"title": "Web search (DuckDuckGo)", "readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "fetch",
        "description": ("Read a web page as plain text, such as a result from web_search. Public websites only. "
                        "Long pages come in pieces: call again with the `start` it gives you to read on."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The page's full address, starting with https://"},
                "max_chars": {"type": "integer", "minimum": 500, "maximum": MAX_CHARS,
                              "description": f"Most characters of text to return (default {DEFAULT_CHARS})."},
                "start": {"type": "integer", "minimum": 0,
                          "description": "Character to start from, to read further into a long page (default 0)."},
            },
            "required": ["url"],
        },
        "annotations": {"title": "Read a web page", "readOnlyHint": True, "openWorldHint": True},
    },
]
HANDLERS = {"search": search, "fetch": fetch}


def call_tool(name: str, arguments: dict) -> dict:
    handler = HANDLERS.get(name)
    if not handler:
        return {"content": [{"type": "text", "text": f"no tool named {name!r}"}], "isError": True}
    try:
        text = handler(**{k: v for k, v in (arguments or {}).items() if v is not None})
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except TypeError as err:
        return {"content": [{"type": "text", "text": f"bad arguments for {name}: {err}"}], "isError": True}
    except (ToolError, ValueError) as err:
        return {"content": [{"type": "text", "text": str(err)}], "isError": True}


def handle(message: dict) -> dict | None:
    """The reply to one JSON-RPC message, or None for a notification."""
    method, msg_id, params = message.get("method"), message.get("id"), message.get("params") or {}
    if msg_id is None:
        return None  # notifications: initialized, cancelled, ...
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "llamakit-websearch", "version": VERSION},
                  "instructions": "web_search searches DuckDuckGo; web_fetch reads a page it found."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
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


def main() -> int:
    args = sys.argv[1:]
    if not args:
        serve_stdio()
        return 0
    if args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    try:
        if args[0] == "--search" and len(args) >= 2:
            time_range = args[args.index("--time") + 1] if "--time" in args[2:-1] else "any"
            print(search(args[1], time_range=time_range))
            return 0
        if args[0] == "--fetch" and len(args) == 2:
            print(fetch(args[1]))
            return 0
    except ToolError as err:
        print(f"websearch.py: {err}", file=sys.stderr)
        return 1
    print("usage: websearch.py [--search QUERY [--time day|week|month|year] | --fetch URL]  (no arguments: MCP over stdio)",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
