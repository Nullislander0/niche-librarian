"""Run a pack's parsers and index what they yield. No topic-specific logic lives here."""
from __future__ import annotations

import json
import logging

from engine.config import EMBEDDING, Pack
from engine.crawl.fetcher import BlockedError, CacheMiss, FetchError, Fetcher
from engine.index.chunk import chunk_markdown
from engine.index.embed import EmbeddingUnavailable, OllamaEmbedder
from engine.index.store import Store
from engine.parsers.base import CrawlContext, Document, StopCrawl, load_parser
from engine.versions import VersionTagger, version_key

log = logging.getLogger("indexer")


def open_store(pack: Pack, reset_embeddings: bool = False) -> Store:
    return Store(pack.db_path, EMBEDDING["dim"], reset_embeddings=reset_embeddings)


def make_fetcher(pack: Pack, offline: bool = False) -> Fetcher:
    from engine.strict import allowed_hosts, is_strict
    c = pack.crawler
    strict = is_strict(pack)
    return Fetcher(
        user_agent=pack.user_agent,
        cache_dir=pack.cache_dir,
        min_interval=float(c["min_interval_seconds"]),
        cache_ttl=int(c["cache_ttl_seconds"]),
        timeout=int(c["timeout_seconds"]),
        respect_robots=strict or bool(c.get("respect_robots", False)),
        robots_eu=bool(c.get("robots_eu", True)),
        ignore_robots=not strict and bool(c.get("ignore_robots", False)),
        allowed_hosts=set(allowed_hosts(pack)) if strict else None,
        offline=offline,
    )


def index_document(store: Store, tagger: VersionTagger, doc: Document) -> bool:
    text = "\n".join([doc.title, doc.content_md, " ".join(doc.tags)])
    versions = set(tagger.tag(text, doc.source)) | set(doc.extra.get("versions") or [])  # parser-declared, e.g. docs
    if doc.parent_id:  # replies inherit the thread's version context
        versions |= set(store.get_version_tags(doc.parent_id))
    return store.upsert(doc, sorted(versions, key=version_key), chunk_markdown(doc.content_md))


class ParseHealth:
    """Notices when a parser quietly stops working: a site changed its layout and documents
    come out empty, untitled, undated or all with the same title (e.g. a site banner)."""
    MIN_DOCS = 10

    def __init__(self, source_type: str):
        self.forum = source_type == "forum"
        self.dated = source_type not in ("docs", "data")    # docs pages often carry no date at all
        self.n = self.empty = self.untitled = self.undated = self.anonymous = 0
        self.root_titles: dict[str, int] = {}

    def add(self, doc: Document) -> None:
        self.n += 1
        self.empty += len((doc.content_md or "").strip()) < 5
        self.untitled += not (doc.title or "").strip()
        self.undated += doc.post_date is None
        self.anonymous += not (doc.author or doc.author_id)
        if doc.parent_id is None and doc.title:
            self.root_titles[doc.title] = self.root_titles.get(doc.title, 0) + 1

    def warnings(self) -> list[str]:
        if self.n < self.MIN_DOCS:
            return []
        out = []
        checks = [(self.empty, "have no content", .2), (self.untitled, "have no title", .2)]
        if self.dated:
            checks.append((self.undated, "have no date", .5))
        for count, what, limit in checks:
            if count / self.n > limit:
                out.append(f"{count} of {self.n} documents {what}")
        if self.forum and self.anonymous / self.n > .5:
            out.append(f"{self.anonymous} of {self.n} forum posts have no author")
        roots = sum(self.root_titles.values())
        if roots >= 5:
            title, count = max(self.root_titles.items(), key=lambda kv: kv[1])
            if count / roots > .5:
                out.append(f"{count} of {roots} threads/pages share the title {title[:60]!r}")
        return out


class _MemoryState(dict):
    def set(self, key, value):
        self[key] = value


def crawl(pack: Pack, source_ids: list[str] | None = None, max_requests: int | None = None,
          embed: bool = True, offline: bool = False, sample: int | None = None) -> dict:
    """Fetch and index. offline=True replays saved API responses from data/cache (a rebuild):
    no network, and crawl state starts fresh in memory so the real resume points are untouched.
    Unchanged documents keep their chunks and embeddings.

    sample=N stops each source after N top-level documents (threads, pages): a quick test
    that a pack works end to end. Sources that list all threads before their replies
    (e.g. vanilla) will show threads without replies in a sample."""
    store = open_store(pack)
    fetcher = make_fetcher(pack, offline=offline)
    tagger = VersionTagger(pack.versions)
    privacy = None
    if pack.author_mode != "keep":
        from engine.privacy import Pseudonymizer
        privacy = Pseudonymizer()
    report: dict = {}
    try:
        for src in pack.sources:
            if source_ids and src.id not in source_ids:
                continue
            if not src.enabled and not source_ids:
                continue
            verdict = str(src.access.get("verdict", "")).lower()
            if verdict in ("blocked", "needs-key") and not offline:
                report[src.id] = {"status": f"skipped: access verdict '{verdict}' ({src.access.get('notes', '')})"}
                log.warning("%s skipped: %s", src.id, report[src.id]["status"])
                continue
            parser_cls = load_parser(src.parser, pack.path)
            from engine.config import check_options
            for problem in check_options(src, parser_cls):
                log.warning("%s", problem)
            state = store.state_for(src.id)
            if offline:  # replay from the start, keeping non-position state (API filter ids, profiles)
                prefixes = getattr(parser_cls, "POSITION_KEY_PREFIXES", ("",))
                state = _MemoryState({k: v for k, v in state.items() if not k.startswith(tuple(prefixes))})
            ctx = CrawlContext(source=src, fetcher=fetcher, state=state,
                               max_requests=max_requests, lookup=store.get_document,
                               log=logging.getLogger(f"crawl.{src.id}"))
            if privacy and offline:   # replay is cheap: learn every handle first, then scrub with all of them
                try:
                    pre = _MemoryState(dict(state))
                    for d in parser_cls(CrawlContext(source=src, fetcher=fetcher, state=pre,
                                                     log=logging.getLogger(f"crawl.{src.id}"))).crawl():
                        if d.author:
                            privacy.learn(d.source, d.author)
                except Exception:  # a partial pre-pass still helps
                    pass
            seen = changed = roots = 0
            health = ParseHealth(src.source_type)
            status = "complete"
            try:
                for doc in parser_cls(ctx).crawl():
                    if sample and doc.parent_id is None:
                        roots += 1
                        if roots > sample:
                            status = f"sampled: first {sample} threads/pages"
                            break
                    seen += 1
                    health.add(doc)
                    if privacy:
                        privacy.apply(doc, pack.author_mode)
                    changed += index_document(store, tagger, doc)
                    if seen % 200 == 0:
                        log.info("%s: %d documents (%d new/changed)", src.id, seen, changed)
            except StopCrawl as e:
                status = f"paused: {e}"
            except CacheMiss as e:
                status = f"replayed until first uncached request ({e})"
            except BlockedError as e:
                status = f"BLOCKED: {e}. Stopped this source; not retrying."
                log.error("%s blocked: %s", src.id, e)
            except FetchError as e:
                status = f"error: {e}"
                log.error("%s failed: %s", src.id, e)
            except Exception as e:  # a parser bug stops this source, not the whole run
                status = f"error: {type(e).__name__}: {e}"
                log.exception("%s crashed; progress so far is kept", src.id)
            store.refresh_top_voted(src.id)
            report[src.id] = {"documents_seen": seen, "new_or_changed": changed,
                              "network_requests": ctx.requests_made, "status": status}
            if warnings := health.warnings():
                report[src.id]["parse_warnings"] = warnings
                for w in warnings:
                    log.warning("%s: %s (has the site's layout changed?)", src.id, w)
            log.info("%s: %s", src.id, report[src.id])
        if privacy and not offline:   # check what this crawl indexed for anything identifying
            from engine.privacy import audit
            crawled = [s for s in report if s in {x.id for x in pack.sources}]
            res = audit(pack, store, crawled)
            report["privacy_audit"] = {"leaks": res["leaks"],
                                       "sources": {k: v["documents_with_leaks"] + v["raw_author_fields"]
                                                   for k, v in res["sources"].items()}}
            if res["leaks"]:
                log.warning("privacy audit found %d documents with identifying details; run "
                            "`librarian privacy audit` for the list", res["leaks"])
        if embed:
            report["embedded_chunks"] = embed_missing(store)
    finally:
        store.close()
    return report


def retag(pack: Pack) -> dict:
    """Recompute version tags from stored content (after editing versions.yaml). No network."""
    store = open_store(pack)
    tagger = VersionTagger(pack.versions)
    db = store.db
    changed = 0
    try:
        # Roots first so replies can inherit their thread's tags.
        rows = db.execute("SELECT doc_id, source, parent_id, title, content_md, tags, extra, version_tags FROM documents "
                          "ORDER BY parent_id IS NOT NULL").fetchall()
        for r in rows:
            text = "\n".join([r["title"] or "", r["content_md"] or "", " ".join(json.loads(r["tags"] or "[]"))])
            versions = set(tagger.tag(text, r["source"])) | set(json.loads(r["extra"] or "{}").get("versions") or [])
            if r["parent_id"]:
                versions |= set(store.get_version_tags(r["parent_id"]))
            new = json.dumps(sorted(versions, key=version_key))
            if new != r["version_tags"]:
                db.execute("UPDATE documents SET version_tags=? WHERE doc_id=?", (new, r["doc_id"]))
                changed += 1
        db.commit()
    finally:
        store.close()
    return {"documents": len(rows), "retagged": changed}


def embed_missing(store: Store, batch: int = 256) -> int | str:
    if not store.vec_ok:
        return "skipped (this Python can't load sqlite-vec; keyword search only)"
    embedder = OllamaEmbedder.from_settings(EMBEDDING)
    if not embedder.available():
        return "skipped (Ollama unavailable); run `librarian embed` later"
    total = 0
    while rows := store.chunks_missing_embeddings(batch):
        texts = [f"{r['title']}\n\n{r['text']}" for r in rows]
        try:
            vecs = embedder.embed_documents(texts)
        except EmbeddingUnavailable as e:
            log.error("embedding stopped: %s", e)
            break
        store.put_embeddings([(r["id"], v) for r, v in zip(rows, vecs)])
        total += len(rows)
        log.info("embedded %d chunks", total)
    return total
