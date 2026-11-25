"""Strict profile: robots honoured, host allowlist (redirects too), and the outward features off."""
import asyncio
import copy

import pytest

from engine import strict
from engine.config import load_pack
from engine.crawl import fetcher as fm
from engine.indexer import make_fetcher


def strict_pack(monkeypatch):
    pack = copy.deepcopy(load_pack("homelab"))
    pack.crawler = {**pack.crawler, "strict": True}
    return pack


def test_allowlist_comes_from_the_pack_and_parser_apis(monkeypatch):
    pack = strict_pack(monkeypatch)
    hosts = strict.allowed_hosts(pack)
    assert "forums.truenas.com" in hosts and "docs.docker.com" in hosts           # configured sources
    assert all("example" not in h for h in hosts)
    assert strict.host_allowed("www.truenas.com", hosts) and not strict.host_allowed("evil.example.net", hosts)


def test_strict_fetcher_honours_robots_and_refuses_other_hosts(monkeypatch):
    pack = strict_pack(monkeypatch)
    f = make_fetcher(pack)
    assert f.respect_robots and f.allowed_hosts
    with pytest.raises(fm.BlockedError, match="allowlist"):
        f.get_text("https://not-configured.example.org/page")
    handler = fm._CheckedRedirects(public=False, allowed=f.allowed_hosts)
    with pytest.raises(fm.BlockedError, match="allowlist"):                         # redirects checked too
        handler.redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example.org/")
    assert make_fetcher(load_pack("homelab")).allowed_hosts is None                 # standard profile


def test_env_switch_and_outward_features_off(monkeypatch, tmp_path):
    monkeypatch.setenv("LIBRARIAN_STRICT", "1")
    monkeypatch.setenv("BRAVE_API_KEY", "test-key-not-real")
    pack = load_pack("homelab")
    assert strict.is_strict(pack)
    from engine.mcp_server.server import build_server
    from engine import config
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    names = {t.name for t in asyncio.run(build_server("homelab").list_tools())}
    assert not names & {"web_search", "read_url", "index_url"} and "search" in names
    from engine.search import Searcher
    from engine.index.store import Store
    assert Searcher(pack, store=Store(":memory:", 16)).cross is None               # no model download
    from engine import watches
    monkeypatch.setattr(watches, "DATA_DIR", tmp_path)
    watches.add(pack, "w", "proxmox", web=True)
    out = watches.run(pack, local=False)
    assert out["web"] == {} and "strict profile" in out["errors"]["w"]
