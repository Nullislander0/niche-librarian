# Security summary

For reviewers: what niche-librarian connects to, what it stores, how it handles secrets, and
how to verify each claim. It is a local search index: Python and SQLite on one machine,
queried by an AI assistant over MCP.

## Profiles

| | Standard | Strict |
|---|---|---|
| Turn on | default | `crawler: {strict: true}` in a pack, or `LIBRARIAN_STRICT=1` for the machine |
| robots.txt | Crawl-delay honoured; Disallow enforced on EU/EEA sites | honoured in full, everywhere |
| Hosts the crawler may contact | those the pack's sources name, plus any public URL an agent or user supplies | **only** those the pack's sources name, checked on every request and every redirect |
| Third-party web search (Brave) | if a key is set | off |
| Agent-supplied URLs (`read_url`, `index_url`), `scout`, `librarian web`, `pages add/read` | on | off |
| Model downloads (optional reranker) | if `fastembed` is installed | off |

`librarian --pack NAME hosts` prints the profile in effect and every host the pack may
contact, with the configuration line that allows each one.

## Network connections (complete list)

| From | To | When |
|---|---|---|
| `engine/crawl/fetcher.py` | the pack's sources (vendor docs, APIs, forums) | `crawl`, `rebuild` with missing cache entries |
| `engine/parsers/partd_formulary.py` | data.cms.gov (HTTP range requests) | only packs using that parser; allowlist enforced in strict |
| `engine/index/embed.py`, `engine/signals.py`, `engine/evaluate.py` | `localhost:11434` (Ollama), configurable | only if Ollama is running; otherwise keyword search |
| `engine/websearch.py` | api.search.brave.com | standard profile, only with `BRAVE_API_KEY` |
| `engine/rank/cross.py` (fastembed) | model download from Hugging Face | standard profile, only if the optional `fastembed` is installed |

Nothing else: no telemetry, no update checks, no analytics. The MCP server speaks over
stdin/stdout to the assistant that starts it and **opens no network port**. (The `mcp` library
includes the OpenTelemetry API; with no SDK or exporter configured it records and sends nothing.)

Every request identifies itself honestly (`niche-librarian/0.1 (personal research index;
polite crawler)`), is paced per host (default 1 s, plus any Crawl-delay), and stops a source on
HTTP 401/403 or a bot-challenge page. There is no proxying, no user-agent disguise, no CAPTCHA
solving and no logging in.

## Requests that come from an agent

- `read_url` and approved pages refuse private, loopback, link-local and cloud-metadata
  addresses, including via redirects (`check_public` in the fetcher). Both are off in strict.
- Fetched pages are handed to the assistant marked as untrusted content.
- `index_url` only queues a page; a person approves it (`librarian pages approve`) before it is
  indexed.

## Data stored on disk

All under `data/` (git-ignored) unless noted:

| Path | Contents |
|---|---|
| `data/<pack>.db` | the index: documents, passages, keyword index, embeddings, crawl state |
| `data/cache/<pack>/` | raw responses, kept for offline rebuilds; credential parameters stripped from URLs |
| `data/logs/`, `data/watches/`, `data/web_pages/`, `data/reports/` | run logs, saved searches, the page approval queue, reports |
| `data/secrets/pseudonym.key` | key for pseudonymizing forum authors (packs that enable it) |
| `~/.config/niche-librarian/packs/` | private pack configurations, outside the repository |

Nothing is written outside these locations. Deleting `data/` removes all collected content.

## Secrets

- API keys come from environment variables or `~/.config/niche-librarian/env`. They are never
  written to the cache (credential query parameters are stripped from cache keys and stored
  URLs), never logged, never put in fixtures, and request headers carrying tokens are not cached.
- The repository refuses them: a CI test fails if a tracked file or fixture contains anything
  that looks like a key, and `tools/pre-push` blocks pushes that contain data, reports or secrets.

## People in forum data

Packs about people can set `privacy: {authors: pseudonymize}`. Authors are stored as stable
keyed pseudonyms, handles are scrubbed from post text, contact details are removed, and
`librarian privacy audit` checks the index for anything left.

## Dependencies

Python 3.11 or later and the standard library, plus:

| Package | Licence | Why |
|---|---|---|
| PyYAML | MIT | reading pack configuration |
| sqlite-vec | MIT or Apache-2.0 | vector search inside SQLite |
| mcp | MIT | the MCP server (brings its own dependencies, e.g. pydantic, starlette, httpx) |
| jeepney (Linux only) | MIT | keeping the desktop awake during long jobs |
| sqlean.py (macOS only) | zlib | an SQLite build that can load extensions |
| fastembed (optional) | Apache-2.0 | optional cross-encoder reranker; not installed by default |
| pytest (development) | MIT | tests |

Ollama is optional and separate. Without it, search runs keyword-only.

## How to verify

```bash
librarian --pack NAME hosts          # profile in effect and every host the pack may contact
librarian --pack NAME check          # configuration problems
python -m pytest -q                  # includes strict-profile, address-guard and repo-hygiene tests
grep -rln "urlopen\|urllib.request" engine   # every module that opens connections (listed above)
```
