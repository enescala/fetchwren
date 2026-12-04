"""Offline tests, run inside the image with networking disabled (make test)."""

import http.client
import http.server
import io
import json
import os
import re
import resource
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import fetch
import server


def call(name, arguments):
    return server.answer({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})["result"]


def text(result):
    return result["content"][0]["text"]


class Protocol(unittest.TestCase):
    def test_version_negotiation(self):
        for requested, expected in [("2025-06-18", "2025-06-18"), ("2099-01-01", "2025-11-25"), ([], "2025-11-25")]:
            with self.subTest(requested=requested):
                reply = server.answer({"id": 1, "method": "initialize", "params": {"protocolVersion": requested}})
                self.assertEqual(reply["result"]["protocolVersion"], expected)

    def test_http_request_validation(self):
        pool = self.enterContext(server.RequestPool())
        site = server.HTTPServer(("127.0.0.1", 0), pool)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        self.addCleanup(site.server_close)
        self.addCleanup(site.shutdown)
        cases = [({}, 200), ({"MCP-Protocol-Version": "2025-11-25"}, 200), ({"MCP-Protocol-Version": "unknown"}, 400),
                 ({"Origin": "http://[::1]:8080"}, 200), ({"Origin": "https://example.org"}, 403),
                 ({"Origin": ""}, 403), ({"Origin": "http://["}, 403), ({"Origin": "http://localhost:70000"}, 403),
                 ({"Content-Length": "invalid"}, 400), ({"Transfer-Encoding": "chunked"}, 400)]
        for headers, status in cases:
            with self.subTest(headers=headers):
                conn = http.client.HTTPConnection("127.0.0.1", site.server_port, timeout=2)
                try:
                    conn.request("POST", "/mcp", '{"id":1,"method":"ping"}', headers)
                    response = conn.getresponse()
                    self.assertEqual(response.status, status)
                    if status >= 400:
                        self.assertEqual(response.getheader("connection"), "close")
                finally:
                    conn.close()

    def test_stdio_recovers_after_oversized_line(self):
        ping = b'{"id":7,"method":"ping"}'
        data = b"x" * 100 + b"\n" + ping + b"\n"
        stdin, out = mock.Mock(buffer=io.BytesIO(data)), io.StringIO()
        with mock.patch.object(server.sys, "stdin", stdin), mock.patch.object(server, "MAX_BODY", len(ping)):
            server.serve_stdio(out)
        replies = {msg["id"]: msg for msg in map(json.loads, out.getvalue().splitlines())}
        self.assertEqual(replies[None]["error"]["message"], "Request too large")
        self.assertEqual(replies[7]["result"], {})

    def test_dispatch_waits_at_capacity(self):
        with server.RequestPool(2) as pool, mock.patch.object(server, "wait", wraps=server.wait) as wait:
            for _ in range(3):
                pool.dispatch(int, "0")
            wait.assert_called_once()
            self.assertLessEqual(len(pool.pending), 2)

    def test_messages(self):
        initialized = server.answer({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-11-25")
        self.assertIsNone(server.answer({"jsonrpc": "2.0", "method": "notifications/initialized"}), "notifications get no response")
        self.assertEqual(server.answer({"jsonrpc": "2.0", "id": "a", "method": "server/discover"})["error"]["code"], -32601)
        self.assertEqual(server.answer({"jsonrpc": "2.0", "id": 0, "method": "ping"}), {"jsonrpc": "2.0", "id": 0, "result": {}})
        self.assertEqual(server.answer_line(b"{")["error"]["code"], -32700)
        self.assertEqual(server.answer_line(b"[]")["error"]["code"], -32600)

    def test_tools(self):
        tools = server.answer({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["search", "fetch"])
        self.assertEqual(tools[0]["inputSchema"]["required"], ["query"])
        self.assertEqual(tools[1]["inputSchema"]["properties"]["offset"]["type"], "number")
        self.assertEqual(text(call("delete", {})), "Unknown tool: delete")
        self.assertTrue(call("delete", {})["isError"])


class Search(unittest.TestCase):
    def test_response_size_limit(self):
        with mock.patch.object(server, "start_engine"), mock.patch.object(server, "MAX_SEARCH_BYTES", 4):
            for size in (4, 5):
                with self.subTest(size=size), mock.patch.object(server.searxng_opener, "open", return_value=io.BytesIO(b"x" * size)):
                    if size == 4:
                        self.assertEqual(server.searxng("x"), b"xxxx")
                    else:
                        with self.assertRaisesRegex(server.ToolError, "too large"):
                            server.searxng("x")

    def search(self, answer, **arguments):
        asked = []

        def searxng(query):
            asked.append(query)
            return answer if isinstance(answer, bytes) else json.dumps(answer).encode()

        with mock.patch.object(server, "searxng", searxng):
            return call("search", arguments), asked

    def test_results(self):
        answer = {
            "answers": ["42", {"answer": "forty-two", "url": "https://a.example"}],
            "infoboxes": [{"infobox": "Rust", "content": "A  language\nfor systems."}],
            "results": [{"title": " First ", "url": "https://one.example", "content": "One\n  two"}, {"title": "No address"},
                        {"url": "https://three.example"}, {"title": "Fourth", "url": "https://four.example"}],
            "unresponsive_engines": [["duckduckgo", "CAPTCHA"]],
        }
        result, asked = self.search(answer, query=" rust ", limit=2)
        self.assertEqual(asked, ["rust"])
        self.assertEqual(text(result), "42\n\nforty-two\n\nRust: A language for systems.\n\n"
                                       "1. First\n   https://one.example\n   One two\n\n2. https://three.example\n   https://three.example")
        result, _ = self.search(answer, query="rust", limit=0)
        self.assertIn("1. First", text(result))
        self.assertNotIn("2. ", text(result))

    def test_snippets_are_truncated(self):
        result, _ = self.search({"results": [{"url": "https://x.example", "content": "a" * 900}]}, query="x")
        self.assertEqual(text(result), "1. https://x.example\n   https://x.example\n   " + "a" * 500 + "…")

    def test_nothing_found(self):
        result, _ = self.search({"results": [], "unresponsive_engines": [["duckduckgo", "CAPTCHA"], ["google", "timeout"]]}, query="x")
        self.assertEqual(text(result), "No results found. Engines that failed: duckduckgo: CAPTCHA; google: timeout")
        result, _ = self.search({"results": []}, query="x")
        self.assertEqual(text(result), "No results found")

    def test_errors(self):
        result, asked = self.search({"results": []}, query="  ")
        self.assertEqual((text(result), result["isError"], asked), ("The query is empty", True, []))
        result, _ = self.search(b"<html>403</html>", query="x")
        self.assertEqual((text(result), result["isError"]), ("the search engine returned an invalid response", True))

    def test_query_encoding(self):
        asked = []

        def urlopen(address, timeout):
            asked.append(address)
            return io.BytesIO(b"{}")

        with mock.patch.object(server, "start_engine"), mock.patch.object(server.searxng_opener, "open", urlopen):
            server.searxng("c++ & rust?")
        self.assertEqual(asked, ["http://127.0.0.1:8888/search?q=c%2B%2B+%26+rust%3F&format=json"])

    def test_redirects_are_not_followed(self):
        # Site stands in for SearXNG, which answers "!!" queries with a redirect.
        site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        self.addCleanup(site.server_close)
        self.addCleanup(site.shutdown)
        with mock.patch.object(server, "start_engine"), mock.patch.object(server, "SEARXNG_PORT", site.server_port):
            result = call("search", {"query": "!! rust"})
        self.assertEqual((text(result), result["isError"]), ('"!!" shortcuts are not supported. Remove "!!" from the query', True))


class Chunks(unittest.TestCase):
    def setUp(self):
        server.pages.clear()
        self.addCleanup(server.pages.clear)
        self.url = "https://one.example/"

    def first_chunk(self):
        first = text(call("fetch", {"url": f" {self.url} "}))
        self.assertTrue(first.startswith(f"# One\n{self.url}\n\n"), first[:50])
        match = re.search(r"Use offset=(\d+) and snapshot=([\w-]+) to continue\]$", first)
        self.assertIsNotNone(match)
        return {"url": self.url, "offset": int(match[1]), "snapshot": match[2]}

    def test_chunks_stay_with_their_snapshot(self):
        original = {"url": self.url, "title": "One", "text": "a" * 40010}
        updated = {**original, "text": "b" * 40010}
        with mock.patch.object(fetch, "fetch", side_effect=[original, updated]) as load:
            first, second = self.first_chunk(), self.first_chunk()
            self.assertEqual(text(call("fetch", first)), "a" * 10)
            self.assertEqual(text(call("fetch", second)), "b" * 10)
            self.assertEqual(text(call("fetch", {**first, "offset": 50000})), "(offset is past the end of the page)")
            self.assertTrue(call("fetch", {**first, "url": "https://other.example/"})["isError"])
            self.assertTrue(call("fetch", {"url": self.url, "offset": 40000})["isError"])
            self.assertEqual(load.call_count, 2)

    def test_expired_snapshot_is_reported_without_refetching(self):
        with mock.patch.object(server, "KEPT_PAGES", 1), mock.patch.object(fetch, "fetch", return_value={
            "url": self.url, "title": "One", "text": "x" * 40001,
        }) as load:
            first = self.first_chunk()
            self.first_chunk()
            result = call("fetch", first)
            self.assertTrue(result["isError"])
            self.assertIn("expired snapshot", text(result))
            self.assertEqual(load.call_count, 2)


class Markdown(unittest.TestCase):
    def test_first_base_href_resolves_relative_links(self):
        url = "https://site.test/news/page"
        for base, target in [("../manual/", "/manual/intro"), ("https://docs.test/v2/", "https://docs.test/v2/intro")]:
            with self.subTest(base=base):
                body = f'<html><head><base target="_self"><base href="{base}"><base href="/ignored/"></head><body><main><a href="intro">Intro</a></main></body></html>'
                self.assertEqual(fetch.page_text(body.encode(), url, "utf-8")[1], f"[Intro]({target})")
    def test_content_after_html_and_in_templates_with_undeclared_utf8(self):
        body = "<html><body><main><p>Post</p></main></body></html><template><p>A reply, sent after the page ✓</p></template>".encode()
        response = type("Response", (), {"charset_encoding": None})
        self.assertIn("A reply, sent after the page ✓", fetch.page_text(body, "https://site.test/", fetch.charset_of(response, body))[1])

    def test_templates_with_only_text_are_dropped(self):
        body = b'<html><body><p>Docs</p><template id="config">{"theme": "dark", "name": "Docs"}</template></body></html>'
        self.assertEqual(fetch.page_text(body, "https://site.test/", "utf-8")[1], "Docs")

    def test_react_streamed_content(self):
        body = b'<html><body><main><h1>Post</h1><!--$?--><template id="B:0"></template><p>Loading</p><!--/$--></main><div hidden id="S:0"><p>A reply</p></div><script>$RC("B:0","S:0")</script></body></html>'
        self.assertEqual(fetch.page_text(body, "https://site.test/", "utf-8")[1].replace("\n\n", " / "), "# Post / A reply")

    def test_links(self):
        body = b'<html><body><p><a href="#details">Details</a> of this page, <a href="/other#top">another page</a>, <a href="//site.test//cdn.test/x">an odd one</a>, <a href="https://else.test/">another site</a> and <a href="/ad?t=' + b"x" * 600 + b'">an ad</a></p></body></html>'
        self.assertEqual(fetch.page_text(body, "https://site.test/page", "utf-8")[1], "Details of this page, [another page](/other#top), [an odd one](https://site.test//cdn.test/x), [another site](https://else.test/) and an ad")

    def test_elements(self):
        body = b"<html><title>T</title><nav>Menu</nav><h2>Steps</h2><ul><li>One</li><li>Two</li></ul><table><tr><td>a</td><td>b</td></tr></table><pre>x  = 1\n  y</pre><footer>Legal</footer></html>"
        self.assertEqual(fetch.page_text(body, "https://site.test/", "utf-8"), ("T", "## Steps\n\n- One\n- Two\n\n| a | b\n\n```\nx  = 1\n  y\n```"))

    def test_table_row_is_one_line(self):
        body = b'<html><body><table><tr><th><p>Name</p></th><th>Size<br>(MB)</th></tr><tr><td></td><td> </td></tr><tr><td><ul><li>a</li><li>b</li></ul></td><td><a href="/x">1</a></td></tr></table></body></html>'
        self.assertEqual(fetch.page_text(body, "https://site.test/", "utf-8")[1], "| Name | Size (MB)\n| - a - b | [1](/x)")

    def test_table_that_lays_out_a_page_is_blocks(self):
        text = b"word " * 300
        body = b"<html><body><table><tr><td>Menu</td><td><table><tr><td>a</td><td>b</td></tr></table></td></tr><tr><td>1<br>2</td><td><pre>x  = 1\n  y</pre></td></tr><tr><td><p>" + text + b"</p><p>End</p></td></tr></table></body></html>"
        self.assertEqual(fetch.page_text(body, "https://site.test/", "utf-8")[1], "Menu\n\n| a | b\n\n1\n2\n\n```\nx  = 1\n  y\n```\n\n" + text.decode().strip() + "\n\nEnd")

    def test_form_content_is_kept(self):
        # Some sites wrap the whole page in a form.
        body = b'<html><body>Shop<form><h1>Board</h1><label>Price <b>10</b></label><input value="1"><select><option>IT</option></select><textarea>Note</textarea><button>Buy</button></form></body></html>'
        self.assertEqual(fetch.page_text(body, "https://site.test/", "utf-8")[1], "Shop\n\n# Board\n\nPrice 10")


BOT_CHECK = (b'<form method="GET" action="/checked"><input type="hidden" name="solution"></form><script>document.cookie = "passed=1";'
         b'document.addEventListener("DOMContentLoaded", async () => { const form = document.forms[0];'
         b'form.elements.namedItem("solution").value = await (async (e) => e + e)("ab"); form.requestSubmit() })</script>')


class Challenge(unittest.TestCase):
    def test_navigation_must_keep_origin(self):
        session = mock.Mock()
        for target in ("http://site.test/next", "https://else.test/next", "http://["):
            with self.subTest(target=target), mock.patch.object(fetch, "run_scripts", return_value={
                "method": "GET", "url": target, "cookie": "check=1",
            }):
                self.assertIsNone(fetch.challenge(session, "https://site.test/", "", time.monotonic() + 1))
        session.cookies.set.assert_not_called()

    def run_scripts(self, html):
        return fetch.run_scripts("https://site.test/checked", html, time.monotonic() + 30)

    def test_solves_bot_check(self):
        self.assertEqual(self.run_scripts(BOT_CHECK.decode()), {"method": "GET", "url": "https://site.test/checked?solution=abab", "cookie": "passed=1"})

    def test_output_limit(self):
        # For an idle page, the complete valid response is "{}\n".
        with mock.patch.object(fetch, "CHALLENGE_OUTPUT_BYTES", 3):
            self.assertEqual(self.run_scripts("<p>Hello</p>"), {})
        with mock.patch.object(fetch, "CHALLENGE_OUTPUT_BYTES", 2):
            self.assertIsNone(self.run_scripts("<p>Hello</p>"))

    def test_only_read_only_navigation_is_forwarded(self):
        self.assertEqual(self.run_scripts(BOT_CHECK.decode().replace('method="GET"', 'method="POST"')), {})
        session = mock.Mock()
        url = "https://site.test/checked"
        for method in ("GET", "HEAD", "POST", "DELETE"):
            step = {"url": url, "method": method, "body": "unused", "cookie": "check=1"}
            with self.subTest(method), mock.patch.object(fetch, "run_scripts", return_value=step):
                session.reset_mock()
                request = fetch.challenge(session, url, "", time.monotonic() + 1)
                if method in ("GET", "HEAD"):
                    self.assertEqual(request, (method, url))
                else:
                    self.assertIsNone(request)
                    session.cookies.set.assert_not_called()

    def test_memory_is_limited(self):
        # Arrays are on the JavaScript heap; typed arrays are outside it.
        for script in ["const kept = []; for (;;) kept.push(new Array(1e6).fill(Math.random()))",
                       "const kept = []; for (;;) kept.push(new Uint8Array(5e7).fill(1))"]:
            with self.subTest(script):
                self.assertFalse(self.run_scripts(f"<script>{script}</script>"))
        self.assertLess(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, fetch.CHALLENGE_KB)

    def test_time_is_limited(self):
        with mock.patch.object(fetch, "CHALLENGE_SECONDS", 1):
            self.assertIsNone(self.run_scripts("<script>for (;;);</script>"))

    def test_fetch_deadline_shortens_runner_timeout(self):
        # Stand in for a busy runner using sleep, which ignores the input.
        with tempfile.TemporaryDirectory() as directory:
            runner = Path(directory) / "runner"
            runner.write_text("#!/bin/sh\nexec sleep 10\n")
            runner.chmod(0o700)
            start = time.monotonic()
            with mock.patch.object(fetch, "CHALLENGE", str(runner)):
                self.assertIsNone(fetch.run_scripts("https://site.test/", "hello", start + 0.15))
            self.assertLess(time.monotonic() - start, 2)

    def test_no_file_or_network_access_after_escaping_vm(self):
        html = ('<script>const host = document.constructor.constructor("return globalThis")(); const tried = [];'
                'try { host.Deno.readTextFileSync("/etc/hostname"); tried.push("read") } catch (e) { tried.push(e.name) }'
                'host.fetch("https://example.com/").then(() => tried.push("fetched"), (e) => tried.push(e.name)).then(() => location.href = "/?" + tried.join(","))</script>')
        self.assertEqual(self.run_scripts(html)["url"], "https://site.test/?NotCapable,NotCapable")


class Addresses(unittest.TestCase):
    def test_stalled_resolver_obeys_fetch_deadline(self):
        with tempfile.NamedTemporaryFile(suffix=".py") as script:
            script.write(b"import time\ntime.sleep(10)\n")
            script.flush()
            start = time.monotonic()
            with mock.patch.object(fetch, "RESOLVER", script.name), mock.patch.object(fetch, "TIMEOUT", 0.1):
                with self.assertRaises(fetch.DeadlineExceeded):
                    fetch.fetch("https://site.test/")
            self.assertLess(time.monotonic() - start, 2)

    def test_rejects_non_public_ips(self):
        for address in ["http://127.0.0.1/", "http://localhost:8080/", "http://10.0.0.1/", "http://172.17.0.1/", "http://192.168.1.1/",
                        "http://169.254.169.254/latest/meta-data/", "http://100.64.0.1/", "http://224.0.0.1/", "http://0.0.0.0/",
                        "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://[fe80::1]/", "http://[64:ff9b::7f00:1]/",
                        "http://[64:ff9b::a9fe:a9fe]/"]:
            with self.subTest(address), self.assertRaisesRegex(fetch.Unreadable, "is not a public address"):
                fetch.fetch(address)

    def test_accepts_public_ips(self):
        for ip in ["93.184.215.14", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"]:
            with self.subTest(ip):
                self.assertTrue(fetch.public(ip))

    def test_rejects_non_http_urls(self):
        for address in ["file:///etc/passwd", "ftp://example.com/", "example.com", "http:///path", "http://example.com:99999/", ""]:
            with self.subTest(address), self.assertRaisesRegex(fetch.Unreadable, r"not an http\(s\) URL"):
                fetch.fetch(address)


class Site(http.server.BaseHTTPRequestHandler):
    """Local stand-in for a public website."""

    def do_GET(self):
        path, query = urlsplit(self.path).path, parse_qs(urlsplit(self.path).query)
        port = self.server.server_port
        agent = self.headers.get("user-agent") or ""
        if path == "/hop":
            self.answer(302, location="/page")
        elif path == "/loop":
            self.answer(302, location="/loop")
        elif path == "/away":
            self.answer(302, location=f"http://127.0.0.2:{port}/page")
        elif path == "/page":
            self.answer(200, b"<title>Arrived</title><p>Arrived</p>")
        elif path == "/plain":
            self.answer(200, b"0123456789", kind="text/plain")
        elif path == "/article":
            self.answer(200, b"<!-- comment before the article --><p>Hello</p>")
        elif path == "/checked":
            passed = query.get("solution") == ["abab"] and "passed=1" in (self.headers.get("cookie") or "")
            self.answer(200, b"<p>Welcome</p>" if passed else BOT_CHECK)
        elif path == "/shell":
            self.answer(200, b"<p>Welcome to the page</p>" if agent.startswith("Slackbot") else b"<nav>" + b'<a href="/page">Page</a>' * 10 + b"</nav><p>Loading...</p><script></script>")
        elif path == "/splash":
            self.answer(200, b"<p>Welcome to the page</p>" if agent.startswith("Slackbot") else b"<p>Checking</p><script></script>")
        elif path == "/anubis":
            self.answer(200, b'<script id="anubis_version">"v1"</script><p>Making sure you\'re not a bot!</p>' if "Mozilla" in agent else b"<p>Welcome</p>")
        elif path == "/previews":
            self.answer(200 if agent.startswith("Slackbot") else 403, b"<p>Welcome</p>")
        elif path == "/refused":
            self.answer(403 if "Safari" in agent else 200)
        elif path == "/picture":
            self.answer(200, b"\x89PNG", kind="image/png")
        elif path == "/search":
            self.answer(302, location="/page")
        elif path == "/drip":
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            try:
                for _ in range(200):
                    self.wfile.write(b"<p>Drop</p>")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass
        else:
            self.answer(404, b"<p>Not here</p>")

    def answer(self, status, body=b"", kind="text/html", location=None):
        self.send_response(status)
        self.send_header("content-type", kind)
        if location:
            self.send_header("location", location)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Fetching(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=cls.site.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.site.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.site.shutdown()
        cls.site.server_close()

    def setUp(self):
        patch = mock.patch.object(fetch, "public", lambda ip: ip == "127.0.0.1")
        patch.start()
        self.addCleanup(patch.stop)

    def test_page(self):
        self.assertEqual(fetch.fetch(self.base + "/page"), {"url": self.base + "/page", "title": "Arrived", "text": "Arrived"})

    def test_redirects(self):
        self.assertEqual(fetch.fetch(self.base + "/hop")["url"], self.base + "/page")
        with self.assertRaisesRegex(fetch.Unreadable, "127.0.0.2 is not a public address"):
            fetch.fetch(self.base + "/away")
        with self.assertRaisesRegex(fetch.Unreadable, "too many redirects"):
            fetch.fetch(self.base + "/loop")

    def test_curl_uses_the_checked_ip(self):
        # curl can't resolve site.test without network.
        env = {"http_proxy": "http://unused.invalid", "no_proxy": "", "NO_PROXY": ""}
        with mock.patch.dict(os.environ, env), mock.patch.object(fetch, "resolve", return_value="127.0.0.1") as resolve:
            self.assertEqual(fetch.fetch(f"http://site.test:{self.site.server_port}/page")["text"], "Arrived")
            resolve.assert_called_once_with("site.test", self.site.server_port, mock.ANY)

    def test_download_limit_and_last_chunk_notice(self):
        url = self.base + "/plain"
        with mock.patch.object(fetch, "MAX_BYTES", 10):
            self.assertEqual(fetch.fetch(url), {"url": url, "title": "", "text": "0123456789"})
        with mock.patch.object(fetch, "MAX_BYTES", 5), mock.patch.object(server, "PAGE_CHARACTERS", 3):
            self.assertEqual(fetch.fetch(url), {"url": url, "title": "", "text": "01234", "truncated": True})
            first = text(call("fetch", {"url": url}))
            self.assertNotIn("truncated", first)
            token = re.search(r"snapshot=([\w-]+)", first)[1]
            last = text(call("fetch", {"url": url, "offset": 3, "snapshot": token}))
            self.assertEqual(last, "34\n\n[Download truncated at 5 bytes. The source has more content.]")

    def test_truncated_html_before_first_element(self):
        with mock.patch.object(fetch, "MAX_BYTES", 8):
            result = call("fetch", {"url": self.base + "/article"})
            self.assertFalse(result.get("isError"))
            self.assertIn("Download truncated at 8 bytes", text(result))

    def test_exhausted_budget_stops_fallbacks(self):
        with mock.patch.object(fetch.time, "monotonic", side_effect=[0, fetch.TIMEOUT]), mock.patch.object(
            fetch, "fetch_in", side_effect=fetch.Blocked("refused")
        ) as attempt:
            with self.assertRaises(fetch.DeadlineExceeded):
                fetch.fetch(self.base)
            self.assertEqual(attempt.call_count, 1)

    def test_bot_check(self):
        self.assertEqual(fetch.fetch(self.base + "/checked"), {"url": self.base + "/checked", "title": "", "text": "Welcome"})

    def test_short_page_with_links_is_not_a_bot_check(self):
        with mock.patch.object(fetch.lxml.html, "fromstring", wraps=fetch.lxml.html.fromstring) as parse:
            self.assertEqual(fetch.fetch(self.base + "/shell")["text"], "Loading...")
            self.assertEqual(parse.call_count, 1)
        roots = fetch.html_roots(b'<a href="/a">A</a><a href="#top">Top</a><a href=" ">None</a><a>None</a><a href="mailto:a@site.test">Mail</a>', "utf-8")
        with mock.patch.object(fetch, "SPARSE_LINKS", 2):
            self.assertTrue(fetch.few_links(roots))

    def test_short_page_without_links_retries_as_link_previews(self):
        with mock.patch.object(fetch, "run_scripts") as solver:
            self.assertEqual(fetch.fetch(self.base + "/splash")["text"], "Welcome to the page")
            solver.assert_not_called()
        with mock.patch.object(fetch, "AGENTS", ()):
            self.assertEqual(fetch.fetch(self.base + "/splash")["text"], "Checking")
        with mock.patch.object(fetch, "FALLBACKS", False):
            self.assertEqual(fetch.fetch(self.base + "/splash")["text"], "Checking")

    def test_blocked_fetch_retries_as_link_previews(self):
        for path in ["/anubis", "/previews"]:
            with self.subTest(path):
                self.assertEqual(fetch.fetch(self.base + path)["text"], "Welcome")
        with self.assertRaisesRegex(fetch.Unreadable, "HTTP 403"):
            fetch.fetch(self.base + "/refused")
        with mock.patch.object(fetch, "AGENTS", ()), self.assertRaisesRegex(fetch.Unreadable, "blocked by a bot check"):
            fetch.fetch(self.base + "/anubis")

    def test_fallbacks_can_be_turned_off(self):
        with mock.patch.object(fetch, "FALLBACKS", False):
            self.assertEqual(fetch.fetch(self.base + "/anubis")["text"], "Making sure you're not a bot!")
            with self.assertRaisesRegex(fetch.Unreadable, "HTTP 403"):
                fetch.fetch(self.base + "/previews")

    def test_slow_page_times_out(self):
        with mock.patch.object(fetch, "TIMEOUT", 1), self.assertRaisesRegex(fetch.Unreadable, "timed out"):
            fetch.fetch(self.base + "/drip")

    def test_unreadable(self):
        with self.assertRaisesRegex(fetch.Unreadable, "HTTP 404"):
            fetch.fetch(self.base + "/missing")
        with self.assertRaisesRegex(fetch.Unreadable, "not a text page: image/png"):
            fetch.fetch(self.base + "/picture")


if __name__ == "__main__":
    unittest.main()
