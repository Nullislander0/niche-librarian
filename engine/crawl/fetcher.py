"""Polite HTTP fetcher: per-host throttle (incl. robots.txt Crawl-delay), identifying user agent, disk cache.

Every network request a parser makes goes through here. If a site refuses us
(robots.txt, 401/403, CAPTCHA page) we raise BlockedError and the crawl for that
source stops. We never retry around a block.
"""
from __future__ import annotations

import gzip
import hashlib
import http.client
import ipaddress
import json
import logging
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zlib
from pathlib import Path

log = logging.getLogger(__name__)

# Signs of a bot-challenge / block page (not a normal page that merely loads a CAPTCHA script for
# a form): the challenge's own title, or Cloudflare's challenge parameters. The phrase must be the
# whole title or be followed by a site separator ("Attention Required! | Cloudflare"), so real pages
# titled "Security Checklist" or "Access denied to SSM parameter..." aren't mistaken for blocks.
# A title match also needs a small page: challenge pages are a few KB, real pages far more
# ("Access Denied - Connect to EC2 Instance..." is a re:Post question, 230 KB).
_CHALLENGE_TITLE = re.compile(
    r"<title[^>]*>\s*(just a moment|attention required|access denied|security check|are you a robot|ddos-guard)"
    r"\s*[.!\u2026]*\s*(?:</title>|[|\u2013\u2014-]\s)", re.I)
_CHALLENGE_MARKERS = re.compile(r"cf-chl-|cf_chl_opt|window\._cf_chl", re.I)
_CHALLENGE_MAX_BYTES = 60_000


def is_offline_error(reason) -> bool:
    """The machine has no network (DNS lookups fail, no route), as opposed to one slow host."""
    if isinstance(reason, socket.gaierror):
        return True
    text = str(reason)
    return any(t in text for t in ("Temporary failure in name resolution", "Name or service not known",
                                   "Network is unreachable", "No route to host"))


def is_challenge(body: str) -> bool:
    head = body[:20000]
    return bool(_CHALLENGE_MARKERS.search(head)
                or (len(body) < _CHALLENGE_MAX_BYTES and _CHALLENGE_TITLE.search(head)))


class FetchError(Exception):
    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class BlockedError(FetchError):
    """The site refused the crawler. Stop and report; do not work around it."""


class CacheMiss(FetchError):
    """Offline mode: the response isn't in the local cache."""


def check_public(url: str) -> None:
    """Refuse URLs whose host is, or resolves to, a private, loopback, link-local or otherwise
    non-public address (your router, localhost services, cloud metadata endpoints). Used for
    URLs that come from agents or web pages rather than from a pack's own config."""
    host = urllib.parse.urlsplit(url).hostname
    if not host:
        raise BlockedError(f"no host in {url}")
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addrs = {ipaddress.ip_address(a[4][0].split("%")[0]) for a in socket.getaddrinfo(host, None)}
        except (socket.gaierror, UnicodeError) as e:
            raise FetchError(f"cannot resolve {host}: {e}") from e
    for ip in addrs:
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise BlockedError(f"{host} is a private or local address ({ip}); not fetched")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Applies the same checks to every redirect: public addresses only, and (strict profile)
    only hosts on the allowlist."""
    def __init__(self, public: bool = True, allowed=None):
        super().__init__()
        self.public, self.allowed = public, allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.public:
            check_public(newurl)      # a public page must not redirect us onto the local network
        if self.allowed is not None:
            check_allowed(newurl, self.allowed)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_PublicRedirects = _CheckedRedirects


def check_allowed(url: str, allowed) -> None:
    from engine.strict import host_allowed
    host = urllib.parse.urlsplit(url).hostname or ""
    if not host_allowed(host, allowed):
        raise BlockedError(f"{host} is not on this pack's host allowlist (strict profile); not fetched")


class Fetcher:
    def __init__(
        self,
        user_agent: str,
        cache_dir: Path,
        min_interval: float = 1.0,
        cache_ttl: int = 86400,
        timeout: int = 30,
        max_retries: int = 3,
        respect_robots: bool = False,
        robots_eu: bool = True,
        ignore_robots: bool = False,
        network_wait: int = 1800,
        public_only: bool = False,
        allowed_hosts=None,
        offline: bool = False,
    ):
        self.user_agent = user_agent
        self.cache_dir = Path(cache_dir)
        self.min_interval = min_interval
        self.cache_ttl = cache_ttl
        self.timeout = timeout
        self.max_retries = max_retries
        self.respect_robots = respect_robots
        self.robots_eu = robots_eu
        self.ignore_robots = ignore_robots  # never read robots.txt (no Disallow, no Crawl-delay)
        self.network_wait = network_wait     # seconds to wait out a network outage (DNS, no route)
        self._offline_waited = 0
        self.public_only = public_only      # refuse private/local addresses, including via redirects
        self.allowed_hosts = set(allowed_hosts) if allowed_hosts is not None else None   # strict profile
        self._openers = {}
        self.offline = offline  # replay from cache only; never touch the network
        self.network_requests = 0
        self._next_allowed: dict[str, float] = {}
        self._host_interval: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}

    # -- public -----------------------------------------------------------

    def get_text(self, url: str, params: dict | None = None, ttl: int | None = None,
                 public_only: bool | None = None, headers: dict | None = None) -> str:
        """public_only=True (or the fetcher's default) refuses private and local addresses.
        headers (e.g. an API token) are sent but never part of the cache key or the cache file."""
        full = build_url(url, params)
        public = self.public_only if public_only is None else public_only
        if public and not self.offline:
            check_public(full)
        if self.allowed_hosts is not None and not self.offline:
            check_allowed(full, self.allowed_hosts)
        ttl = self.cache_ttl if ttl is None else ttl
        if self.offline:
            cached = self._cache_read(full, float("inf"))
            if cached is None:
                raise CacheMiss(f"not in cache: {full}")
            return cached
        if ttl > 0:
            cached = self._cache_read(full, ttl)
            if cached is not None:
                return cached
        if not self.ignore_robots:
            self._check_robots(full)
        body = self._request(full, public, headers)
        self._cache_write(full, body)
        return body

    def get_json(self, url: str, params: dict | None = None, ttl: int | None = None,
                 headers: dict | None = None):
        return json.loads(self.get_text(url, params, ttl, headers=headers))

    def pause_host(self, url: str, seconds: float) -> None:
        """Honour a server-requested backoff (e.g. Stack Exchange's `backoff` field)."""
        host = urllib.parse.urlsplit(url).netloc
        self._next_allowed[host] = max(self._next_allowed.get(host, 0), time.monotonic() + seconds)
        log.info("backing off %s for %.0fs at the server's request", host, seconds)

    # -- internals --------------------------------------------------------

    def _throttle(self, host: str) -> None:
        wait = self._next_allowed.get(host, 0) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._next_allowed[host] = time.monotonic() + self._host_interval.get(host, self.min_interval)

    def _request(self, url: str, public_only: bool = False, headers: dict | None = None) -> str:
        host = urllib.parse.urlsplit(url).netloc
        req = urllib.request.Request(
            url, headers={"User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate", **(headers or {})}
        )
        delay = 5.0
        attempt = -1
        while attempt < self.max_retries:
            attempt += 1
            self._throttle(host)
            self.network_requests += 1
            try:
                opener = self._opener(public_only)
                with opener(req, timeout=self.timeout) as resp:
                    body = _decode(resp.read(), resp.headers)
                    ctype = resp.headers.get("Content-Type", "")
                if "html" in ctype and is_challenge(body):
                    raise BlockedError(f"challenge/CAPTCHA page served for {url}", 200)
                return body
            except urllib.error.HTTPError as e:
                body = _decode(e.read(), e.headers) if e.fp else ""
                if e.code in (401, 403, 407):
                    raise BlockedError(f"HTTP {e.code} for {url} (blocked or login required)", e.code, body)
                if e.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    retry_after = e.headers.get("Retry-After", "")
                    wait = float(retry_after) if retry_after.isdigit() else delay
                    log.warning("HTTP %s from %s; retrying in %.0fs", e.code, host, wait)
                    time.sleep(wait)
                    delay *= 2
                    continue
                raise FetchError(f"HTTP {e.code} for {url}", e.code, body)
            except (OSError, http.client.HTTPException) as e:
                # URLError, timeouts mid-read, resets, TLS errors, truncated bodies (e.g. the
                # network dropping when the machine suspends): retry with backoff.
                reason = getattr(e, "reason", None) or e
                if is_offline_error(reason) and self.wait_for_network(host):
                    attempt -= 1   # the network came back: retry without using up an attempt
                    continue
                if attempt < self.max_retries:
                    log.warning("network error for %s (%s); retrying in %.0fs", host, reason, delay)
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise FetchError(f"network error for {url}: {reason}")
        raise FetchError(f"gave up on {url}")

    def wait_for_network(self, host: str) -> bool:
        """After a DNS / no-route failure, wait (up to network_wait seconds in all, per fetcher)
        for the host to resolve again. True if it came back. Outages longer than that still fail."""
        while self._offline_waited < self.network_wait:
            log.warning("network down (cannot reach %s); waiting for it to come back", host)
            time.sleep(30)
            self._offline_waited += 30
            try:
                socket.getaddrinfo(host.split(":")[0], 443)
                log.info("network is back after %ds", self._offline_waited)
                return True
            except OSError:
                continue
        return False

    def _opener(self, public_only: bool):
        if not public_only and self.allowed_hosts is None:
            return urllib.request.urlopen
        key = (public_only, self.allowed_hosts is not None)
        if key not in self._openers:
            self._openers[key] = urllib.request.build_opener(
                _CheckedRedirects(public=public_only, allowed=self.allowed_hosts)).open
        return self._openers[key]

    def _check_robots(self, url: str) -> None:
        """Read the host's robots.txt once. Its Crawl-delay is always honoured (pacing is about
        load). Its Disallow rules are enforced for EU/EEA hosts, or everywhere with
        respect_robots (see CRAWLER in engine/config.py)."""
        parts = urllib.parse.urlsplit(url)
        host = parts.netloc
        rp = self._robots.get(host)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            robots_url = f"{parts.scheme}://{host}/robots.txt"
            try:
                rp.parse(self._request(robots_url).splitlines())
            except BlockedError:
                rp.disallow_all = True
            except FetchError as e:
                if (e.status and 400 <= e.status < 500) or not self._enforce(host):
                    rp.allow_all = True  # no robots.txt: everything allowed
                else:
                    raise BlockedError(f"could not read {robots_url}: {e}")
            delay = rp.crawl_delay(self.user_agent)
            if delay:
                self._host_interval[host] = max(self.min_interval, float(delay))
            self._robots[host] = rp
        if self._enforce(host) and not rp.can_fetch(self.user_agent, url):
            raise BlockedError(f"robots.txt disallows {url} (EU/EEA host)" if not self.respect_robots
                               else f"robots.txt disallows {url}")

    def _enforce(self, host: str) -> bool:
        return self.respect_robots or (self.robots_eu and is_eu_host(host))

    def _cache_path(self, url: str) -> Path:
        h = hashlib.sha256(cache_key(url).encode()).hexdigest()
        return self.cache_dir / h[:2] / f"{h}.json"

    def _cache_read(self, url: str, ttl: int) -> str | None:
        path = self._cache_path(url)
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if time.time() - entry["fetched_at"] > ttl:
            return None
        return entry["body"]

    def _cache_write(self, url: str, body: str) -> None:
        path = self._cache_path(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"url": cache_key(url), "fetched_at": time.time(), "body": body}),
                        encoding="utf-8")


CREDENTIAL_PARAMS = {"key", "api_key", "apikey", "access_token", "token", "client_secret"}


def cache_key(url: str) -> str:
    """The URL without credential parameters: cache entries survive a key rotation, and keys
    are never written to disk."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query or not any(k.lower() in CREDENTIAL_PARAMS
                                  for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)):
        return url
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in CREDENTIAL_PARAMS]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(kept)))


EU_TLDS = {"at", "be", "bg", "hr", "cy", "cz", "dk", "ee", "fi", "fr", "de", "gr", "hu", "ie", "it", "lv",
           "lt", "lu", "mt", "nl", "pl", "pt", "ro", "sk", "si", "es", "se", "eu", "is", "li", "no"}


def is_eu_host(host: str) -> bool:
    """EU/EEA country-code domains. A heuristic: EU sites on .com aren't detected."""
    return host.split(":")[0].rstrip(".").rsplit(".", 1)[-1].lower() in EU_TLDS


def to_ascii_url(url: str) -> str:
    """Percent-encode non-ASCII characters (e.g. accented slugs); existing %XX escapes are kept."""
    return urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")


def build_url(url: str, params: dict | None) -> str:
    url = to_ascii_url(url)
    if not params:
        return url
    query = urllib.parse.urlencode({k: v for k, v in sorted(params.items()) if v is not None})
    return f"{url}{'&' if '?' in url else '?'}{query}"


def _decode(raw: bytes, headers) -> str:
    enc = (headers.get("Content-Encoding") or "").lower()
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    elif enc == "deflate":
        raw = zlib.decompress(raw)
    charset = headers.get_content_charset() if hasattr(headers, "get_content_charset") else None
    return raw.decode(charset or "utf-8", errors="replace")
