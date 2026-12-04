"""Fetch a web page as {"url", "title", "text"}, with "truncated": true when the body exceeds MAX_BYTES.

Only public IPs are reached: the host and every redirect target are resolved and checked, and curl
is pinned to the checked IP. A page with scripts but no text is treated as a JavaScript bot check:
challenge.mjs runs its scripts offline, and the fetch follows the navigation they trigger.
Usage: fetch.py <url>
"""

import codecs
import ipaddress
import json
import os
import re
import selectors
import subprocess
import sys
import time
from select import PIPE_BUF
from urllib.parse import urldefrag, urljoin, urlsplit

import lxml.etree
import lxml.html
from curl_cffi import CurlECode, CurlInfo, CurlOpt, requests
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi._wrapper import ffi, lib

MAX_BYTES = 2 << 20
MAX_REDIRECTS = 5
REDIRECTS = (301, 302, 303, 307, 308)
# Seconds for a whole fetch, not for each request.
TIMEOUT = 30
MAX_ADDRESS = 500
CHALLENGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "challenge")
RESOLVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resolve.py")
ROUNDS = 2
# A page with scripts, less text and fewer links than this may be a bot check that answers like a
# page. Short pages and JavaScript apps look the same.
SPARSE = 1000
SPARSE_LINKS = 10
CHALLENGE_SECONDS = 10
# Maximum encoded navigation (URL, method and cookies), including the trailing newline.
CHALLENGE_OUTPUT_BYTES = 64 << 10
# RLIMIT_DATA for challenge.mjs. It reserves about 370 MB at start, so this leaves it about 400 MB.
CHALLENGE_KB = 768 << 10
NAT64 = ipaddress.ip_network("64:ff9b::/96")

DROPPED = {
    "script", "style", "noscript", "svg", "canvas", "iframe", "object", "head", "nav", "footer", "aside", "button", "select", "textarea",
}
DROPPED_ROLES = {"navigation", "banner", "contentinfo", "complementary", "search", "dialog"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
BLOCKS = {
    "address", "article", "blockquote", "details", "div", "dl", "dd", "dt", "fieldset", "figcaption", "figure", "form", "header", "hr",
    "main", "ol", "p", "section", "summary", "table", "td", "th", "ul",
}
# The most text in a table cell for its row to be one line. A table that lays out a page has cells with more.
CELL = 1000

# React's streaming SSR moves late content into place with $RC(boundary, content) and
# $RS(segment, placeholder).
STREAMED = re.compile(r'\$(RC|RS)\("([^"]+)","([^"]+)"\)')


class Unreadable(Exception):
    """An error message for the agent, when a page can't be read."""


class DeadlineExceeded(Unreadable):
    def __init__(self):
        super().__init__("could not load the page: timed out")


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise DeadlineExceeded()
    return seconds


def inline(text):
    return re.sub(r"\s+", " ", text or "")


def render(node, page_url, link_base, out):
    tag = node.tag if isinstance(node.tag, str) else None
    if tag is None or tag in DROPPED or node.get("role") in DROPPED_ROLES or node.get("hidden") is not None or node.get("aria-hidden") == "true":
        return
    # Streamed pages put content in <template>, but one with only text holds data, like a site's settings as JSON.
    if tag == "template" and not len(node):
        return
    if tag == "pre":
        out.append("\n\n```\n" + node.text_content().strip("\n") + "\n```\n\n")
        return
    if tag == "tr" and (row := cells(node, page_url, link_base)) is not None:
        if any(row):
            out.append("\n| " + " | ".join(row))
        return
    if tag == "br":
        out.append("\n")
    elif tag in BLOCKS:
        out.append("\n\n")
    elif tag in HEADINGS:
        out.append("\n\n" + "#" * int(tag[1]) + " ")
    elif tag == "li":
        out.append("\n- ")

    start = len(out)
    out.append(inline(node.text))
    for child in node:
        render(child, page_url, link_base, out)
        out.append(inline(child.tail))
    if tag == "a" and node.get("href") is not None:
        try:
            href = urljoin(link_base, node.get("href").strip())
        except ValueError:
            return
        label = "".join(out[start:]).strip()
        if label and len(href) <= MAX_ADDRESS and href.startswith(("http://", "https://")) and urldefrag(href)[0] != urldefrag(page_url)[0]:
            # A link within the site is written from the site's root, when that leads back to the same address.
            path = href.removeprefix(urljoin(page_url, "/")[:-1])
            out[start:] = [f"[{label}]({path if urljoin(page_url, path) == href else href})"]

    if tag in BLOCKS or tag in HEADINGS:
        out.append("\n\n")


def cells(row, page_url, link_base):
    """The cells of a table row, when the row is one line. None for a row that lays out a page, with a long text, code or another table: its cells are blocks."""
    if next(row.iter("pre", "table"), None) is not None:
        return None
    found = list(row.iter("td", "th"))
    if not found or any(len(inline(cell.text_content())) > CELL for cell in found):
        return None
    return [inline(text_of([cell], page_url, link_base)) for cell in found]


def move_into_place(source, anchor):
    if source.text:
        previous = anchor.getprevious()
        if previous is not None:
            previous.tail = (previous.tail or "") + source.text
        else:
            anchor.getparent().text = (anchor.getparent().text or "") + source.text
    for child in list(source):
        anchor.addprevious(child)
    source.drop_tree()


def place_streamed(roots):
    calls = [call for root in roots for script in root.iter("script") for call in STREAMED.findall(script.text or "")]
    if not calls:
        return
    found = {node.get("id"): node for root in roots for node in root.xpath("descendant-or-self::*[@id]")}
    for call, first, second in calls:
        moved, there = (found.get(first), found.get(second)) if call == "RS" else (found.get(second), found.get(first))
        if moved is None or there is None or moved.getparent() is None or there.getparent() is None:
            continue
        if call == "RS":
            move_into_place(moved, there)
            there.drop_tree()
            continue
        # The loading fallback runs up to the matching <!--/$--> comment.
        loading, depth, end = [there], 0, None
        for node in there.itersiblings():
            if node.tag is lxml.etree.Comment:
                if node.text == "/$" and depth == 0:
                    end = node
                    break
                depth += {"$": 1, "$?": 1, "$!": 1, "/$": -1}.get(node.text, 0)
            loading.append(node)
        if end is not None:
            for node in loading:
                node.getparent().remove(node)
            move_into_place(moved, end)


def text_of(nodes, page_url, link_base):
    out = []
    for node in nodes:
        render(node, page_url, link_base, out)
    lines, code = [], False
    for line in "".join(out).split("\n"):
        if line.strip() == "```":
            line, code = "```", not code
        lines.append(line.rstrip() if code else line.strip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def html_roots(body, charset):
    # lxml doesn't know every charset name that Python does.
    if charset and charset != "utf-8":
        body = body.decode(charset, errors="replace").encode()
    document = lxml.html.fromstring(body, parser=lxml.html.HTMLParser(encoding="utf-8") if charset else None)
    # lxml parses content after </html> as extra root elements.
    return [document, *document.itersiblings()]


def render_page(roots, base):
    document = roots[0]
    title = document.findtext(".//title") or ""
    try:
        href = document.xpath("string((//base[@href])[1]/@href)")
        link_base = urljoin(base, href.strip())
        if urlsplit(link_base).scheme in ("data", "javascript"):
            link_base = base
    except ValueError:
        link_base = base
    place_streamed(roots)
    text = text_of(roots, base, link_base)
    mains = document.xpath("//main") or document.xpath("//article")
    if len(mains) == 1:
        main = text_of(mains, base, link_base)
        if len(main) * 2 > len(text):
            text = main
    return inline(title).strip(), text


def page_text(body, base, charset):
    return render_page(html_roots(body, charset), base)


def few_links(roots):
    """Count navigable links, including menus, only until the sparse-page threshold."""
    count = 0
    for root in roots:
        for anchor in root.iter("a"):
            href = (anchor.get("href") or "").strip().lower()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                count += 1
                if count >= SPARSE_LINKS:
                    return False
    return True


def charset_of(response, body):
    """None leaves the detection to lxml, which assumes Latin-1 when the page doesn't declare one."""
    named = response.charset_encoding
    if named:
        try:
            return codecs.lookup(named).name
        except LookupError:
            pass
    try:
        # Truncating at MAX_BYTES may have split the last character.
        codecs.getincrementaldecoder("utf-8")().decode(body, final=False)
        return "utf-8"
    except UnicodeDecodeError:
        return None


def public(ip):
    ip = ipaddress.ip_address(ip.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip in NAT64:
        ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def resolve(host, port, deadline):
    # getaddrinfo has no timeout. A separate process lets us cancel and reap a stalled
    # system resolver without leaking threads or delaying unrelated fetches.
    try:
        result = subprocess.run([sys.executable, "-IS", RESOLVER, host, str(port)], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=remaining(deadline), check=True)
    except subprocess.TimeoutExpired:
        raise DeadlineExceeded() from None
    except (OSError, subprocess.CalledProcessError):
        raise Unreadable(f"could not resolve {host}") from None
    return result.stdout.decode("ascii").strip()


def pin(session, address, deadline):
    """Pin the session's next request to a checked IP, so that curl never does its own DNS lookup."""
    parts = urlsplit(address)
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        port = None
    if parts.scheme not in ("http", "https") or not parts.hostname or port is None:
        raise Unreadable(f"not an http(s) URL: {address}")
    ip = resolve(parts.hostname, port, deadline)
    if not public(ip):
        raise Unreadable(f"{parts.hostname} is not a public address")
    # curl_cffi doesn't build the curl_slist that CONNECT_TO takes.
    pinned = lib.curl_slist_append(ffi.NULL, f"::{f'[{ip}]' if ':' in ip else ip}:{port}".encode())
    session.curl_options = {CurlOpt.CONNECT_TO: ffi.gc(pinned, lib.curl_slist_free_all), CurlOpt.PROXY: b""}


def response_kind(status, content_type, location):
    if status in REDIRECTS and location:
        return None
    if FALLBACKS and status in REFUSALS:
        raise Blocked(f"could not load the page: HTTP {status}")
    if status >= 400:
        raise Unreadable(f"could not load the page: HTTP {status}")
    kind = (content_type or "text/html").partition(";")[0].strip().lower()
    if not (kind.startswith("text/") or kind.endswith(("json", "xml", "javascript"))):
        raise Unreadable(f"not a text page: {kind}")
    return kind


def request_page(session, deadline, method, address):
    """Bound decoded bytes at curl's write callback, before they can accumulate in a queue."""
    body = bytearray()
    stopped = False

    def receive(chunk):
        nonlocal stopped
        if not body:
            # Stop consuming redirect and error bodies as soon as their headers are available.
            curl = session.curl
            status = curl.getinfo(CurlInfo.RESPONSE_CODE)
            try:
                content_type = curl.getinfo(CurlInfo.CONTENT_TYPE) or b""
                stopped = response_kind(status, content_type.decode("latin-1"), curl.getinfo(CurlInfo.REDIRECT_URL)) is None
            except Unreadable:
                stopped = True
        if not stopped:
            body.extend(chunk[:MAX_BYTES + 1 - len(body)])
            stopped = len(body) > MAX_BYTES
        return CURL_WRITEFUNC_ERROR if stopped else len(chunk)

    pin(session, address, deadline)
    session.curl_options[CurlOpt.TIMEOUT_MS] = max(1, int(remaining(deadline) * 1000))
    try:
        response = session.request(method, address, timeout=20, allow_redirects=False, content_callback=receive)
    except requests.exceptions.RequestException as error:
        if not stopped or error.code != CurlECode.WRITE_ERROR or error.response is None:
            raise Unreadable(f"could not load the page: {str(error).split('. See ')[0]}") from error
        response = error.response
    return response, body


def load(session, deadline, method, address):
    """Redirects are followed here, not by curl, so that each target is checked."""
    for _ in range(MAX_REDIRECTS + 1):
        response, body = request_page(session, deadline, method, address)
        location = response.headers.get("location")
        kind = response_kind(response.status_code, response.headers.get("content-type"), location)
        if kind is not None:
            if FALLBACKS and any(mark in body for mark in BOT_CHECKS):
                raise Blocked("could not load the page: blocked by a bot check")
            truncated = len(body) > MAX_BYTES
            if truncated:
                body.pop()
            return address, kind, charset_of(response, body), bytes(body), truncated
        address = urljoin(address, location)
    raise Unreadable("could not load the page: too many redirects")


def run_scripts(address, html, deadline):
    """Return the navigation that the page's scripts trigger, {} if none, or None if the run fails."""
    # The shell becomes challenge.mjs, so that the timeout kills the right process.
    command = ["/bin/sh", "-c", f'ulimit -d {CHALLENGE_KB} && exec "$0"', CHALLENGE]
    deadline = min(deadline, time.monotonic() + CHALLENGE_SECONDS)
    pending = memoryview(json.dumps({"url": address, "html": html}).encode())
    output = bytearray()
    if time.monotonic() >= deadline:
        return None
    try:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                # Feed input and drain output concurrently. Neither pipe may block the deadline.
                with selectors.DefaultSelector() as pipes:
                    pipes.register(child.stdin, selectors.EVENT_WRITE)
                    pipes.register(child.stdout, selectors.EVENT_READ)
                    while pipes.get_map():
                        left = deadline - time.monotonic()
                        if left <= 0:
                            return None
                        for key, _ in pipes.select(left):
                            if key.fileobj is child.stdin:
                                try:
                                    pending = pending[os.write(key.fd, pending[:PIPE_BUF]):]
                                except BrokenPipeError:
                                    pending = b""
                                if not pending:
                                    pipes.unregister(child.stdin)
                                    child.stdin.close()
                            else:
                                chunk = os.read(key.fd, min(8192, CHALLENGE_OUTPUT_BYTES + 1 - len(output)))
                                if not chunk:
                                    pipes.unregister(child.stdout)
                                output.extend(chunk)
                                if len(output) > CHALLENGE_OUTPUT_BYTES:
                                    return None
                if child.wait(timeout=max(0, deadline - time.monotonic())):
                    return None
            finally:
                child.kill()
        step = json.loads(output)
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        return None
    return step if isinstance(step, dict) else None


def challenge(session, address, html, deadline):
    step = run_scripts(address, html, deadline)
    if not step or step.get("method") not in ("GET", "HEAD") or not isinstance(step.get("url"), str):
        return None
    site = urlsplit(address)
    try:
        target = urlsplit(step["url"])
    except ValueError:
        return None
    if target.scheme != site.scheme or target.netloc != site.netloc:
        return None
    cookie = step.get("cookie", "")
    if not isinstance(cookie, str):
        return None
    for pair in cookie.split(";"):
        name, _, value = pair.strip().partition("=")
        if name:
            session.cookies.set(name, value, domain=site.hostname)
    return step["method"], step["url"]


def fetch_in(session, address, deadline):
    """Returns the page, and whether it may be a bot check that answers like a page."""
    request = ("GET", address)
    shown = None
    for sent_on in range(ROUNDS + 1):
        url, kind, charset, body, truncated = load(session, deadline, *request)
        remaining(deadline)
        page = {"url": shown or url, "title": ""}
        if truncated:
            page["truncated"] = True
        if kind not in ("text/html", "application/xhtml+xml") or not body.strip():
            page["text"] = body.decode(charset or "utf-8", errors="replace")
            return page, False
        try:
            roots = html_roots(body, charset)
        except lxml.etree.ParserError:
            if not truncated:
                raise
            # The retained prefix may end before the first renderable element.
            page["text"] = ""
            return page, False
        title, text = render_page(roots, url)
        scripted = any(next(root.iter("script"), None) is not None for root in roots)
        if text or truncated or sent_on == ROUNDS or not scripted:
            break
        request = challenge(session, url, body.decode(charset or "utf-8", errors="replace"), deadline)
        if request is None:
            break
        # Report the requested URL, not the bot check's.
        shown = shown or url
    sparse = FALLBACKS and not truncated and scripted and len(text) < SPARSE and few_links(roots)
    page.update(title=title, text=text)
    return page, sparse


# MARK: Fallbacks
#
# Workarounds for sites that block a fetch, found by trial against tests/bots.py. With FALLBACKS
# off (server.py --no-fallbacks) none of this applies.

FALLBACKS = True
# 202 and 405 are AWS WAF's challenge and CAPTCHA.
REFUSALS = {202, 401, 403, 405, 429}
# Anubis and Akamai, which answer 200.
BOT_CHECKS = (b'id="anubis_version"', b'id="sec-if-cpt-container"')
# The link previews of Slack and iMessage.
AGENTS = (
    "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_11_1) AppleWebKit/601.2.4 (KHTML, like Gecko) Version/9.0.1 Safari/601.2.4 facebookexternalhit/1.1 Facebot Twitterbot/1.0",
)


class Blocked(Unreadable):
    """The site answered with a bot check. Another user agent may get through."""


def fetch(address):
    """Fetch a page as Markdown. Raises Unreadable on failure."""
    deadline = time.monotonic() + TIMEOUT
    page = refusal = None
    try:
        with requests.Session(impersonate="safari") as session:
            page, sparse = fetch_in(session, address, deadline)
        remaining(deadline)
        if not (FALLBACKS and sparse):
            return page
    except Blocked as error:
        refusal = error
    for agent in AGENTS:
        remaining(deadline)
        try:
            with requests.Session(headers={"user-agent": agent}) as session:
                other, _ = fetch_in(session, address, deadline)
            remaining(deadline)
        except DeadlineExceeded:
            raise
        except Unreadable:
            continue
        # Some sites answer the agents they don't serve with an empty page.
        if len(other["text"]) > (len(page["text"]) if page else 0):
            return other
    remaining(deadline)
    if page:
        return page
    raise refusal


if __name__ == "__main__":
    try:
        json.dump(fetch(sys.argv[1]), sys.stdout, ensure_ascii=False, indent=1)
    except Unreadable as error:
        sys.exit(str(error))
