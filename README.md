<p align="center"><img src="docs/banner.svg" width="100%" alt="FetchWren — web search and Markdown for AI agents"></p>

FetchWren gives MCP clients two tools. Use `search` to find pages across several search engines, then use `fetch` to read a page as Markdown. Both run in one Docker container without a browser or search API keys.

[Install](#install) · [How it works](#how-it-works) · [Comparison](#comparison)

## Comparison

These measurements come from the upstream project on which FetchWren is based. The highlighted row shows that baseline. [Original benchmark](https://github.com/Belluxx/sharp-search/tree/0bd65502f6e06bb12c970aaa6b9a1a4e610f26a0#comparison)

<picture>
  <source media="(max-width: 767px)" srcset="docs/bench-stacked.svg">
  <img src="docs/bench.svg" width="100%" alt="Bot-protected pages fetched, out of 64: Exa 69%, FetchWren 66%, Scrapling stealth 48%, mcp-searxng 38%, Scrapling HTTP 33%, wigolo 31%, DuckDuckGo MCP 23%, Fetch MCP 16%, open-webSearch 13%, Claude Code 13%, Playwright MCP 9%. Peak memory: Fetch MCP 94 MB, DuckDuckGo MCP 94 MB, open-webSearch 176 MB, FetchWren 235 MB, Scrapling HTTP 240 MB, Playwright MCP 773 MB, Scrapling stealth 1,226 MB, mcp-searxng 1,243 MB, wigolo 2,682 MB. Tool definition size in characters: FetchWren 974, Fetch MCP 1,161, Claude Code 2,024, Exa 2,430, open-webSearch 2,792, DuckDuckGo MCP 3,161, mcp-searxng 7,602, Playwright MCP 22,260, wigolo 36,043, Scrapling 49,861.">
</picture>

<details>
<summary>All results</summary>

| Server | Pages fetched | Search hits | Median fetch | Median search | Peak memory | Image | Tool definitions |
|---|--:|--:|--:|--:|--:|--:|--:|
| Exa <sub>hosted</sub> | 44/64 (69%) | 29/30 | 0.52 s | 0.70 s | – | – | 2,430 (2 tools) |
| **FetchWren** | **42/64 (66%)** | **30/30** | **0.95 s** | **0.92 s** | **235 MB** | **376 MB** | **974 (2 tools)** |
| Scrapling stealth <sub>headless browser</sub> | 31/64 (48%) | – | 6.68 s | – | 1,226 MB | 1,583 MB | 49,861 (17 tools) |
| mcp-searxng <sub>with FlareSolverr, headless browser</sub> | 24/64 (38%) | 29/30 | 2.42 s | 0.42 s | 1,243 MB | 1,218 MB | 7,602 (4 tools) |
| Scrapling HTTP | 21/64 (33%) | – | 0.34 s | – | 240 MB | 1,583 MB | 49,861 (17 tools) |
| wigolo <sub>headless browser</sub> | 20/64 (31%) | 7/30 | 3.67 s | 2.82 s | 2,682 MB | 2,242 MB | 36,043 (10 tools) |
| DuckDuckGo MCP | 15/64 (23%) | 0/30 | 0.22 s | 1.10 s | 94 MB | 193 MB | 3,161 (2 tools) |
| Fetch MCP | 10/64 (16%) | – | 0.48 s | – | 94 MB | 295 MB | 1,161 (1 tool) |
| open-webSearch | 8/64 (13%) | 26/30 | 0.45 s | 1.95 s | 176 MB | 598 MB | 2,792 (6 tools) |
| Claude Code <sub>built-in WebSearch and WebFetch</sub> | 8/64 (13%) | 24/30 | 2.18 s | 5.49 s | – | – | 2,024 (2 tools) |
| Playwright MCP <sub>headless browser</sub> | 6/64 (9%) | – | 0.82 s | – | 773 MB | 1,135 MB | 22,260 (25 tools) |

Search hits: queries, out of 30, with the expected page in the top 5 results.

</details>

## Install

Build the image from a checkout of FetchWren with Docker and Make installed:

```sh
git clone https://github.com/enescala/fetchwren.git
cd fetchwren
make build
```

After a FetchWren image release, you can also install the published image with `docker pull ghcr.io/enescala/fetchwren`. Both methods use the same image name.

Register FetchWren with your MCP client using one of the following commands.

**Claude Code**

```sh
claude mcp add -s user fetchwren -- docker run -i --rm ghcr.io/enescala/fetchwren
```

**Codex**

```sh
codex mcp add fetchwren -- docker run -i --rm ghcr.io/enescala/fetchwren
```

**Pi**

```sh
pi mcp add fetchwren --exposure direct -- docker run -i --rm ghcr.io/enescala/fetchwren
```

[Install in Cursor](https://cursor.com/install-mcp?name=fetchwren&config=eyJjb21tYW5kIjoiZG9ja2VyIiwiYXJncyI6WyJydW4iLCItaSIsIi0tcm0iLCJnaGNyLmlvL2VuZXNjYWxhL2ZldGNod3JlbiJdfQ==) · [Install in VS Code](https://insiders.vscode.dev/redirect/mcp/install?name=fetchwren&config=%7B%22command%22%3A%22docker%22%2C%22args%22%3A%5B%22run%22%2C%22-i%22%2C%22--rm%22%2C%22ghcr.io%2Fenescala%2Ffetchwren%22%5D%7D)

## How it works

![The agent calls server.py over MCP. search goes through SearXNG to search engines; fetch goes through fetch.py to websites, with bot checks solved in a Deno sandbox.](docs/how-it-works.svg)

- **search** asks a SearXNG instance inside the container, which queries several search engines at once and merges their results
- **fetch** requests the page with Safari's TLS fingerprint and returns it as Markdown
- **Bot checks**: challenge scripts run offline in happy-dom. FetchWren follows only GET and HEAD navigations.

For a long page, pass the original URL and the returned `snapshot` and `offset` to read the next chunk. If the snapshot has expired, fetch the URL again to start a fresh read. FetchWren keeps up to 2 MiB of the response body and marks the last available chunk when the source exceeds that limit.

## Blocked pages

A fetch sends requests as Safari. If a site blocks it, it is fetched again as the link previews
of Slack and iMessage. To skip those retries, add `--no-fallbacks`:

```sh
docker run -i --rm ghcr.io/enescala/fetchwren --no-fallbacks
```

## Security

- fetch only connects to public IPs, including after redirects, so it can't reach localhost or your
  LAN.
- Bot-check scripts run in [happy-dom](https://github.com/capricorn86/happy-dom), inside a Deno
  sandbox with no file, process or network access + a time and memory limit.

For extra hardening:

```sh
docker run -i --rm --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges --memory 512m ghcr.io/enescala/fetchwren
```
