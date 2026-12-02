"""Higher Logic communities (e.g. community.ibm.com). One Document per post.

No public API: thread pages are server-rendered ASP.NET. Threads are discovered from the
site's sitemaps and filtered by URL slug. Each post sits in a `rptMessageList` row with the
author's name link, a "Posted ..." line (relative, like "12 days ago", for recent posts;
a date for older ones) and the body in `messageContentColumn`. Signatures are the block
between two dashed lines at the end of a post; the last signature line is usually the
poster's company, which marks vendor staff (`staff_company`).

Options (sources.yaml):
  base_url: https://community.ibm.com
  sitemap: https://community.ibm.com/sitemap.xml
  sections: [discussion, question]            # path segment after /community/user/
  include_slugs: ['maximo|\\bmas\\b']           # a thread is kept if any regex matches its slug
  staff_company: '^IBM$'                       # last signature line -> is_vendor_staff
  refresh_days: 30
"""
from __future__ import annotations

import html
import re
import time
from datetime import datetime
from typing import Iterator

from engine.crawl.fetcher import FetchError
from engine.parsers.base import CrawlContext, Document
from engine.parsers.html_md import html_to_markdown

_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_ROW = re.compile(r'id="[\w]*rptMessageList_pnlRowItem_(\d+)"')
_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400,
          "month": 30 * 86400, "year": 365 * 86400}
_FORMATS = ("%m/%d/%y %I:%M %p", "%m/%d/%Y %I:%M %p", "%m/%d/%y", "%m-%d-%Y %I:%M %p", "%m-%d-%Y %H:%M", "%m-%d-%Y", "%b %d, %Y %I:%M %p", "%b %d, %Y",
            "%B %d, %Y", "%d %b %Y")


def posted_date(text: str, now: float) -> int | None:
    """'Posted 12 days ago' -> now - 12 days; 'Posted 03-14-2023 09:12 AM' -> that date."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or "")).strip()
    m = re.search(r"Posted\s+(.*?)(?:\s+Edited by|$)", text, re.S)
    s = re.sub(r"\s+", " ", m.group(1) if m else text).strip()
    m = re.match(r"(an?|\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago", s, re.I)
    if m:
        n = 1 if m.group(1).lower() in ("a", "an") else int(m.group(1))
        return int(now - n * _UNITS[m.group(2).lower()])
    if re.match(r"yesterday", s, re.I):
        return int(now - 86400)
    for fmt in _FORMATS:
        try:
            return int(datetime.strptime(s, fmt).timestamp())
        except ValueError:
            continue
    return None


def split_signature(body_html: str) -> tuple[str, list[str]]:
    """(body without signature, signature lines). Signatures sit between dashed lines."""
    m = re.search(r"-{10,}\s*(?:<br\s*/?>\s*)+(.*?)-{10,}\s*(?:<br\s*/?>\s*)*$", body_html.strip(), re.S | re.I)
    if not m:
        return body_html, []
    lines = [html.unescape(re.sub(r"<[^>]+>", "", x)).strip() for x in re.split(r"<br\s*/?>", m.group(1))]
    return body_html[:m.start()], [x for x in lines if x]


def thread_posts(page: str) -> list[dict]:
    """Posts on a thread page: key, author, author_id, posted text, body html, best answer flag."""
    starts = [(m.start(), m.group(1)) for m in _ROW.finditer(page)]
    posts = []
    for i, (pos, n) in enumerate(starts):
        row = page[pos:starts[i + 1][0] if i + 1 < len(starts) else len(page)]
        # The user id is the biobubblekey; profile links are either ?UserKey=... or /people/<slug>.
        name = re.search(r'NameLink_%s"[^>]*?biobubblekey="([\w-]+)"[^>]*>([^<]*)</a>' % n, row)
        posted = re.search(r'lblApprovedDateEditedBy_%s"[^>]*>(.*?)</span>' % n, row, re.S)
        key = re.search(r'data-message-key="([\w-]+)"', row)
        b0 = row.find("messageContentColumn")
        b1 = row.find("AttachmentPreviewPanel_%s" % n)
        if b0 < 0:
            continue
        body = row[row.find(">", b0) + 1: b1 if b1 > 0 else len(row)]
        body = body[:body.rfind("<div")] if b1 > 0 else body   # drop the attachment panel's opening tag
        posts.append({
            "key": key.group(1) if key else n,
            "author_id": name.group(1) if name else None,
            "author": html.unescape(name.group(2)).strip() if name else None,
            "posted": posted.group(1) if posted else "",
            "body": body,
            "best": bool(re.search(r"best-?answer(?!Alert)", row[:b0], re.I)),
        })
    return posts


class Parser:
    POSITION_KEY_PREFIXES = ("thread:",)

    def __init__(self, ctx: CrawlContext):
        self.ctx = ctx
        o = ctx.options
        self.base = o["base_url"].rstrip("/")
        self.sitemap = o.get("sitemap", self.base + "/sitemap.xml")
        self.sections = set(o.get("sections", ["discussion", "question"]))
        self.include = [re.compile(p, re.I) for p in o.get("include_slugs", [])]
        self.staff = re.compile(o["staff_company"], re.I) if o.get("staff_company") else None
        self.refresh = int(o.get("refresh_days", 30)) * 86400

    def _threads(self) -> list[str]:
        urls, queue = [], [self.sitemap]
        while queue:
            self.ctx.check_budget()
            body = self.ctx.fetcher.get_text(queue.pop(0), ttl=86400)
            for loc in _LOC.findall(body):
                loc = html.unescape(loc)
                if loc.endswith(".xml"):
                    queue.append(loc)
                    continue
                m = re.match(re.escape(self.base) + r"/community/user/([^/]+)/([^/?#]+)$", loc)
                if not m or m.group(1) not in self.sections:
                    continue
                if not self.include or any(p.search(m.group(2)) for p in self.include):
                    urls.append(loc)
        self.ctx.log.info("%d matching threads in sitemap", len(urls))
        return list(dict.fromkeys(urls))

    def crawl(self) -> Iterator[Document]:
        now = time.time()
        for url in self._threads():
            key = f"thread:{url}"
            seen = self.ctx.state.get(key)
            if seen and now - seen < self.refresh:
                continue
            self.ctx.check_budget()
            try:
                page = self.ctx.fetcher.get_text(url, ttl=self.refresh)
            except FetchError as e:
                if e.status not in (404, 410):
                    raise
                self.ctx.log.warning("gone (HTTP %s), skipping: %s", e.status, url)
                page = None
            if page:
                yield from self.parse(url, page, now)
            self.ctx.state.set(key, now)

    def parse(self, url: str, page: str, fetched: float) -> Iterator[Document]:
        title = re.search(r"<title>(.*?)</title>", page, re.S)
        title = html.unescape(re.sub(r"\s*\|.*$", "", title.group(1).strip())) if title else url
        posts = thread_posts(page)
        if not posts:
            self.ctx.log.warning("no posts found in %s", url)
            return
        sid = self.ctx.source.id
        root = f"{sid}:t:{posts[0]['key']}"
        section = url.replace(self.base, "").strip("/").split("/")[2]
        for i, p in enumerate(posts):
            body, sig = split_signature(p["body"])
            company = sig[-1] if len(sig) >= 2 else None
            kind = "question" if i == 0 else ("answer" if p["best"] else "reply")
            yield Document(
                doc_id=root if i == 0 else f"{sid}:p:{p['key']}", source=sid,
                source_type=self.ctx.source.source_type, kind=kind,
                url=url if i == 0 else f"{url}#{p['key']}", title=title,
                content_md=html_to_markdown(body, base_url=self.base + "/"),
                post_date=posted_date(p["posted"], fetched), author=p["author"], author_id=p["author_id"],
                is_accepted=kind == "answer", parent_id=None if i == 0 else root,
                is_vendor_staff=bool(self.staff and company and self.staff.search(company)),
                extra={"author_label": " / ".join(sig[1:]) or None, "section": section},
            )
