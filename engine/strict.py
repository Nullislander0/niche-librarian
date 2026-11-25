"""The strict profile: a conservative mode for environments that review what software may do.

Turn it on per pack (`crawler: {strict: true}` in sources.yaml) or for every pack on a machine
(`LIBRARIAN_STRICT=1`). With it on:

  - robots.txt is honoured in full (Disallow rules everywhere, not only on EU sites)
  - the crawler may contact only hosts the pack's own configuration names: the URLs in its
    sources' options, plus the fixed API hosts its parsers use, plus `crawler.allowed_hosts`.
    Redirects to any other host are refused too.
  - web watches and the MCP `web_search` tool are off (no third-party search API)
  - the MCP `read_url` and `index_url` tools are off (no fetching of URLs an agent supplies),
    and so are `librarian web`, `scout` and `pages add/read`
  - the optional cross-encoder reranker is off (it downloads a model on first use)

`librarian hosts` prints the profile in effect and every host a pack may contact.
"""
from __future__ import annotations

import inspect
import os
import re
import sys

from engine.config import Pack

_URL_HOST = re.compile(r"https?://([A-Za-z0-9.-]+)")


def is_strict(pack: Pack | None = None) -> bool:
    if os.environ.get("LIBRARIAN_STRICT", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    return bool(pack and (pack.crawler or {}).get("strict"))


def _norm(host: str) -> str:
    host = host.lower().strip(".")
    return host[4:] if host.startswith("www.") else host


def _option_urls(value) -> list[str]:
    if isinstance(value, str):
        return [m.group(0) for m in re.finditer(r"https?://[A-Za-z0-9.-]+", value.replace("\\.", "."))]
    if isinstance(value, dict):
        return [u for v in value.values() for u in _option_urls(v)]
    if isinstance(value, list):
        return [u for v in value for u in _option_urls(v)]
    return []


def allowed_hosts(pack: Pack) -> dict[str, list[str]]:
    """{host: [why it's allowed]} for every host the pack's configuration names."""
    from engine.parsers.base import load_parser
    out: dict[str, list[str]] = {}

    def add(h, why):
        h = _norm(h)
        if h:
            out.setdefault(h, [])
            if why not in out[h]:
                out[h].append(why)

    for s in pack.sources:
        if s.id in ("web_pages", "web_results"):
            continue
        for u in _option_urls(s.options):
            add(_URL_HOST.match(u).group(1), f"source {s.id}: configured URL")
        if s.parser == "stackexchange" and s.options.get("site"):
            add(f"{s.options['site']}.stackexchange.com", f"source {s.id}: site")
        try:
            mod = sys.modules[load_parser(s.parser, pack.path).__module__]
            for h in set(_URL_HOST.findall(inspect.getsource(mod))):
                # real hosts only: not documentation examples ("docs.example.com") or fragments
                if "." in h.strip(".") and "example" not in h and h != "localhost":
                    add(h, f"source {s.id}: {s.parser} parser's API")
        except (ImportError, OSError, TypeError):
            pass
    for h in (pack.crawler or {}).get("allowed_hosts") or []:
        add(h, "crawler.allowed_hosts")
    return dict(sorted(out.items()))


def host_allowed(host: str, allowed) -> bool:
    h = _norm(host.split(":")[0])
    return any(h == a or h.endswith("." + a) for a in allowed)
