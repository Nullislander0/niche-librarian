"""Safe Software's FME changelog (fme.safe.com/changelog): every fix and addition per release.

The page embeds its data as JSON (an x-data attribute): one entry per FME Form or FME Flow
release, each listing changes with a type (Fixed, Added) and build number. That makes it the
place to answer "is this a known bug, and which build fixed it?".

Options (sources.yaml):
  url: https://fme.safe.com/changelog/
  version_prefix: fme            # version tags read "fme 2026.4" (match versions.yaml products)
  refresh_days: 7

One Document per release ("FME Form 2026.4 changes"), fixes listed before additions, each
line with its build number.
"""
from __future__ import annotations

import html
import json
import re
import time
from datetime import datetime, timezone
from typing import Iterator

from engine.parsers.base import CrawlContext, Document

_XDATA = re.compile(r'x-data="window\.safe\.change_log\((.*?)\)"', re.S)


def parse_changelog(page: str) -> list[dict]:
    """[{product, key, version, beta, date, entries: [{summary, change_type, build}]}]."""
    m = _XDATA.search(page)
    if not m:
        return []
    data = json.loads(html.unescape(m.group(1)))
    out = []
    for p in data.get("posts") or []:
        meta, post = p.get("meta") or {}, p.get("post") or {}
        out.append({"product": meta.get("project_name") or post.get("post_title", ""),
                    "key": meta.get("project_key", ""), "version": meta.get("version_name", ""),
                    "beta": str(meta.get("beta", "")) == "1", "date": post.get("post_modified_gmt") or post.get("post_date_gmt"),
                    "entries": [e for e in p.get("entries") or [] if e.get("summary")]})
    return out


class Parser:
    POSITION_KEY_PREFIXES = ("changelog",)

    def __init__(self, ctx: CrawlContext):
        self.ctx = ctx
        o = ctx.options
        self.url = o.get("url", "https://fme.safe.com/changelog/")
        self.prefix = o.get("version_prefix", "fme")
        self.refresh = int(o.get("refresh_days", 7)) * 86400

    def crawl(self) -> Iterator[Document]:
        now = time.time()
        if now - (self.ctx.state.get("changelog") or 0) < self.refresh:
            return
        self.ctx.check_budget()
        releases = parse_changelog(self.ctx.fetcher.get_text(self.url, ttl=self.refresh))
        if not releases:
            self.ctx.log.warning("no changelog data found at %s (page layout changed?)", self.url)
        for r in releases:
            if r["entries"]:
                yield self._doc(r)
        self.ctx.state.set("changelog", now)

    def _doc(self, r: dict) -> Document:
        fixed = [e for e in r["entries"] if e.get("change_type") == "Fixed"]
        other = [e for e in r["entries"] if e.get("change_type") != "Fixed"]
        line = lambda e: f"- {e['summary']} (build {e.get('build', '?')})"
        parts = [f"Changes in {r['product']} {r['version']}{' (beta)' if r['beta'] else ''}, from Safe Software's changelog."]
        if fixed:
            parts += ["", f"## Fixed ({len(fixed)})", *map(line, fixed)]
        if other:
            parts += ["", f"## Added and changed ({len(other)})",
                      *[f"- {e.get('change_type', 'Changed')}: {e['summary']} (build {e.get('build', '?')})" for e in other]]
        builds = [int(e["build"]) for e in r["entries"] if str(e.get("build", "")).isdigit()]
        when = None
        if r["date"]:
            try:
                when = int(datetime.fromisoformat(str(r["date"])).replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                pass
        slug = re.sub(r"[^a-z0-9.]+", "-", f"{r['key'] or r['product']}-{r['version']}".lower()).strip("-")
        return Document(
            doc_id=f"{self.ctx.source.id}:{slug}", source=self.ctx.source.id, source_type=self.ctx.source.source_type,
            kind="release_notes", url=self.url, title=f"{r['product']} {r['version']} changes ({len(fixed)} fixed)",
            content_md="\n".join(parts), post_date=when, updated_date=when, tags=[r["product"]],
            extra={"versions": [f"{self.prefix} {r['version']}" if self.prefix else r["version"]],
                   "builds": [min(builds), max(builds)] if builds else None, "beta": r["beta"],
                   "fixed": len(fixed), "added": len(other)})
