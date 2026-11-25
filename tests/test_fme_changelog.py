"""FME changelog: releases from the page's embedded JSON, fixes first, version-tagged."""
import html
import json

from engine.config import SourceConfig
from engine.parsers.base import CrawlContext
from engine.parsers.fme_changelog import Parser, parse_changelog

DATA = {"posts": [{"post": {"post_title": "FMEFORM2026.4", "post_modified_gmt": "2026-11-25 07:03:26"},
                   "meta": {"project_key": "FMEFORM", "project_name": "FME Form", "version_name": "2026.4", "beta": "1"},
                   "entries": [{"summary": "Esri Geodatabase Writer: features silently skipped", "change_type": "Fixed",
                                "build": "26804"},
                               {"summary": "ExpressionEvaluator: add @if", "change_type": "Added", "build": "26803"}]},
                  {"post": {"post_title": "FMEFLOW2026.3"}, "meta": {"project_key": "FMEFLOW", "project_name": "FME Flow",
                                                                     "version_name": "2026.3"}, "entries": []}],
        "current_version": "2026.3"}
PAGE = f'<div x-data="window.safe.change_log({html.escape(json.dumps(DATA))})"></div>'


class DictState(dict):
    def set(self, k, v):
        self[k] = v


class Fake:
    network_requests = 0

    def get_text(self, url, params=None, ttl=None, **kw):
        return PAGE


def test_releases_become_version_tagged_documents_with_fixes_first():
    assert len(parse_changelog(PAGE)) == 2
    src = SourceConfig(id="fme_changes", parser="fme_changelog", source_type="release_notes", options={})
    state = DictState()
    docs = list(Parser(CrawlContext(source=src, fetcher=Fake(), state=state)).crawl())
    assert len(docs) == 1                                        # the release with no entries is skipped
    d = docs[0]
    assert d.title == "FME Form 2026.4 changes (1 fixed)" and d.extra["versions"] == ["fme 2026.4"]
    assert d.content_md.index("## Fixed") < d.content_md.index("## Added")
    assert "silently skipped (build 26804)" in d.content_md and d.extra["builds"] == [26803, 26804]
    assert list(Parser(CrawlContext(source=src, fetcher=Fake(), state=state)).crawl()) == []   # within refresh window
