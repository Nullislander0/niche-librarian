"""AWS re:Post (repost.aws): questions with their answers, and Knowledge Center articles.

There's no public API, but every page embeds its data as Next.js JSON (__NEXT_DATA__): a
question with its answers (accepted flag, votes, and author flags isAwsEmployee / isExpert /
isModerator), or a Knowledge Center article (AWS's own troubleshooting write-ups). Pages are
discovered from the site's sitemaps and filtered by URL slug before fetching, then by product
tag after.

Options (sources.yaml):
  sitemap: https://repost.aws/sitemap.xml
  sections: [questions, knowledge-center]     # which URL sections to read (English pages only)
  include_slugs: ['glue', 'ec2|windows']       # a page is fetched if any regex matches its slug
  include_tags: 'AWS Glue|Amazon EC2'          # ...and kept if a product tag matches (optional)
  refresh_days: 30
"""
from __future__ import annotations

import html
import json
import re
import time
from datetime import datetime
from typing import Iterator

from engine.crawl.fetcher import FetchError
from engine.parsers.base import CrawlContext, Document

_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_NEXT = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
BASE = "https://repost.aws"


def _ts(s: str | None) -> int | None:
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()) if s else None
    except ValueError:
        return None


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def page_props(page: str) -> dict | None:
    m = _NEXT.search(page)
    if not m:
        return None
    try:
        return json.loads(m.group(1))["props"]["pageProps"]
    except (ValueError, KeyError, TypeError):
        return None


def section_of(url: str) -> str | None:
    """'questions' or 'knowledge-center' for English pages; None for other languages or pages."""
    m = re.match(re.escape(BASE) + r"/(questions|knowledge-center|articles)/(.+)$", url)
    return m.group(1) if m else None


class Parser:
    POSITION_KEY_PREFIXES = ("page:",)

    def __init__(self, ctx: CrawlContext):
        self.ctx = ctx
        o = ctx.options
        self.sitemap = o.get("sitemap", BASE + "/sitemap.xml")
        self.sections = set(o.get("sections", ["questions", "knowledge-center"]))
        self.include = [re.compile(p, re.I) for p in o.get("include_slugs", [])]
        self.tags = re.compile(o["include_tags"], re.I) if o.get("include_tags") else None
        self.refresh = int(o.get("refresh_days", 30)) * 86400

    def _pages(self) -> list[str]:
        urls, queue = [], [self.sitemap]
        while queue:
            self.ctx.check_budget()
            body = self.ctx.fetcher.get_text(queue.pop(0), ttl=86400)
            for loc in _LOC.findall(body):
                loc = html.unescape(loc)
                if loc.endswith(".xml"):
                    queue.append(loc)
                    continue
                sec = section_of(loc)
                if sec not in self.sections:
                    continue
                slug = loc.rstrip("/").rsplit("/", 1)[-1]
                if not self.include or any(p.search(slug) for p in self.include):
                    urls.append(loc)
        self.ctx.log.info("%d matching pages in sitemap", len(urls))
        return list(dict.fromkeys(urls))

    def crawl(self) -> Iterator[Document]:
        now = time.time()
        for url in self._pages():
            key = f"page:{url}"
            seen = self.ctx.state.get(key)
            if seen and now - seen < self.refresh:
                continue
            self.ctx.check_budget()
            try:
                props = page_props(self.ctx.fetcher.get_text(url, ttl=self.refresh))
            except FetchError as e:
                if e.status not in (404, 410):
                    raise
                self.ctx.log.warning("gone (HTTP %s), skipping: %s", e.status, url)
                props = None
            if props:
                yield from self.parse(url, props)
            self.ctx.state.set(key, now)

    def _keep(self, tags: list[str]) -> bool:
        return not self.tags or any(self.tags.search(t) for t in tags)

    def parse(self, url: str, props: dict) -> Iterator[Document]:
        if props.get("question"):
            yield from self._question(url, props["question"])
        elif props.get("kcArticle"):
            yield from self._article(url, props["kcArticle"], "kc")
        elif props.get("article"):
            yield from self._article(url, props["article"], "art")

    def _question(self, url: str, q: dict) -> Iterator[Document]:
        tags = [t.get("name") for t in q.get("tags") or [] if t.get("name")]
        if (q.get("language") or "en") != "en" or not self._keep(tags):
            return
        sid = self.ctx.source.id
        root = f"{sid}:q:{q['id']}"
        title = q.get("title") or ""
        yield self._doc(root, None, "question", url, title, q.get("description") or "", q, tags)
        for a in q.get("answers") or []:
            if a.get("status", "APPROVED") != "APPROVED":
                continue
            kind = "answer" if a.get("accepted") else "reply"
            yield self._doc(f"{sid}:a:{a['id']}", root, kind, f"{url}#{a['id']}", title,
                            a.get("body") or "", a, tags)

    def _article(self, url: str, a: dict, prefix: str) -> Iterator[Document]:
        tags = [t.get("name") for t in a.get("tags") or [] if t.get("name")]
        if (a.get("language") or "en") != "en" or not self._keep(tags):
            return
        body = "\n\n".join(filter(None, [a.get("description"), a.get("body")]))
        doc = self._doc(f"{self.ctx.source.id}:{prefix}:{a.get('id') or a.get('onlineGroupId')}", None,
                        "article", url, a.get("title") or "", body, a, tags)
        if prefix == "kc":   # Knowledge Center: AWS's own support write-ups
            doc.source_type, doc.is_vendor_staff = "kb", True
        yield doc

    def _doc(self, doc_id, parent, kind, url, title, body, item, tags) -> Document:
        au = item.get("author") or {}
        flags = [k[2:].lower() for k in ("isAwsEmployee", "isExpert", "isModerator", "isCse") if au.get(k)]
        return Document(
            doc_id=doc_id, source=self.ctx.source.id, source_type=self.ctx.source.source_type, kind=kind,
            url=url, title=title, content_md=body.strip(),
            post_date=_ts(item.get("createdAt")), updated_date=_ts(item.get("updatedAt") or item.get("createdAt")),
            author=au.get("displayName"), author_id=au.get("id"),
            score=_int(item.get("votes")), is_accepted=kind == "answer", parent_id=parent, tags=tags,
            is_vendor_staff=bool(au.get("isAwsEmployee") or au.get("isCse")),
            extra={"author_label": ", ".join(flags) or None,
                   "recognized_expert": bool(au.get("isExpert")),
                   "views": _int(item.get("views"))},
        )
