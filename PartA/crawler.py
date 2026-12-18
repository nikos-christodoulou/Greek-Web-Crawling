#!/usr/bin/env python3
"""
Greek website crawler for Assignment 2, part A.

What it does, per domain (a domain = registered domain, e.g. news.gr for
www.news.gr and blog.news.gr, as tldextract defines it):
  1. robots.txt (RFC 9309), then the homepage: https://domain/, http://domain/,
     https://www.domain/, http://www.domain/ - the first that works.
  2. Runs the assignment's Greek check on the homepage (greek_check.py):
     Greek words / all words >= 0.5. Blank homepages are left out.
  3. Greek domains go on the list and their homepage text is saved (needed
     for the sample). Links on Greek pages (homepage + a few inner pages) to
     other domains are queued, so the crawl spreads through the Greek web.

Rules it keeps:
  - at most 1 request per second per domain (every request: robots.txt,
    tdmrep.json, each redirect hop, every page), more if robots.txt asks;
  - robots.txt is respected, plus TDM/noindex opt-outs.

Two machines can share the work: --shard 0/2 and --shard 1/2 split the
domains by hash, and --exchange-dir hands each machine the domains the other
one discovered (point it at a shared/synced folder).

Usage:
    python crawler.py crawl --seeds seeds.txt --shard 0/2 --exchange-dir ~/Dropbox/greek
    python crawler.py stats
    python crawler.py domains domains.txt      # the final list, one domain per line
"""
from __future__ import annotations

import argparse
import codecs
import csv
import fnmatch
import glob
import hashlib
import html as html_lib
import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
import zlib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import lxml.html
import requests
import tldextract
import urllib3

from PartA.greek_check import Check, check_html

log = logging.getLogger("greek-crawler")

# ---------------------------------------------------------------------------
# Domains
# ---------------------------------------------------------------------------
# Default tldextract behaviour (no private suffixes), as the assignment says:
# blog.example.blogspot.com -> blogspot.com. Bundled suffix list, no network.
_EXTRACT = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=False)


def registered_domain(host: str | None) -> str | None:
    if not host:
        return None
    ext = _EXTRACT(host.lower().strip().rstrip("."))
    dom = getattr(ext, "top_domain_under_public_suffix", None)
    if dom is None:  # older tldextract
        dom = ext.registered_domain
    return dom or None  # None for IPs, localhost, bare suffixes


def domain_of_url(url: str) -> str | None:
    try:
        return registered_domain(urlsplit(url).hostname)
    except ValueError:
        return None


def shard_of(domain: str, nshards: int) -> int:
    return int(hashlib.md5(domain.encode()).hexdigest()[:8], 16) % nshards


GREEK_TLDS = (".gr", ".cy", ".xn--qxam", ".ελ")

# Best-first: each extra Greek homepage linking to a waiting domain lowers its
# priority number by 1 (lower = checked sooner), down to this floor: the
# priority of .gr/.cy seeds, so a domain many Greek sites link to can catch up
# with them but never jump ahead.
BOOST_FLOOR = 0

SKIP_EXT = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|ico|bmp|pdf|docx?|xlsx?|pptx?|zip|rar|7z|gz|tar|"
    r"mp[34]|m4a|avi|mov|wmv|webm|ogg|wav|exe|dmg|apk|css|js|json|xml|rss|woff2?|ttf)$", re.I)

# Platforms and infrastructure linked from everywhere; never Greek homepages.
DEFAULT_EXCLUDE = {
    "facebook.com", "fb.com", "instagram.com", "twitter.com", "x.com", "t.co",
    "youtube.com", "youtu.be", "google.com", "goo.gl", "linkedin.com", "tiktok.com",
    "pinterest.com", "whatsapp.com", "telegram.org", "t.me", "apple.com", "microsoft.com",
    "amazon.com", "bit.ly", "addtoany.com", "googleapis.com", "gstatic.com",
    "googletagmanager.com", "google-analytics.com", "doubleclick.net",
    "googlesyndication.com", "cloudflare.com", "jsdelivr.net", "w3.org", "schema.org",
    "wordpress.org", "wordpress.com", "gravatar.com", "vimeo.com", "spotify.com",
    "soundcloud.com", "flickr.com", "tumblr.com", "reddit.com", "github.com",
    "creativecommons.org", "archive.org", "wikipedia.org", "wikimedia.org", "mozilla.org",
    "adobe.com", "paypal.com", "viber.com", "messenger.com", "booking.com",
    "tripadvisor.com", "airbnb.com", "europa.eu", "issuu.com", "slideshare.net",
}

# ---------------------------------------------------------------------------
# Storage (main thread only)
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS domains (
    domain        TEXT PRIMARY KEY,
    status        TEXT NOT NULL DEFAULT 'queued',
        -- queued | working | foreign | greek | not_greek | blank | blocked | opted_out | down
    shard         INTEGER,
    priority      INTEGER NOT NULL DEFAULT 0,
    depth         INTEGER NOT NULL DEFAULT 0,
    source        TEXT,             -- 'seed:<label>' or the Greek domain that linked here
    exported      INTEGER NOT NULL DEFAULT 0,
    attempts      INTEGER NOT NULL DEFAULT 0,
    discovered_at REAL,
    checked_at    REAL,
    homepage_url  TEXT,             -- the URL requested
    final_url     TEXT,             -- after redirects
    http_status   INTEGER,
    encoding      TEXT,
    share         REAL,             -- Greek share, reference way (spaced)
    share_joined  REAL,
    share_visible REAL,
    share_naive   REAL,
    greek_words   INTEGER,
    words         INTEGER,
    title         TEXT,
    html_lang     TEXT,
    error         TEXT,
    compliance    TEXT              -- JSON: robots.txt / tdmrep / opt-out record
);
CREATE INDEX IF NOT EXISTS idx_queue ON domains(status, priority);
CREATE TABLE IF NOT EXISTS texts (domain TEXT PRIMARY KEY, text BLOB);  -- zlib, homepage text
CREATE TABLE IF NOT EXISTS imported_files (name TEXT PRIMARY KEY, at REAL);
"""
FINAL = ("greek", "not_greek", "blank", "blocked", "opted_out", "down")


class Store:
    def __init__(self, path: str, shard: int = 0, nshards: int = 1):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.shard, self.nshards = shard, nshards

    def enqueue(self, rows: list[tuple[str, int, int, str]], already_shared: bool = False,
                from_greek: bool = False) -> int:
        """rows: (domain, depth, priority, source). New domains are queued if
        they belong to this shard, 'foreign' otherwise. Known ones keep their
        status; queued/foreign ones get the better priority. already_shared:
        the other machine has these too (seed files), so don't send them.
        from_greek: the links come from a Greek homepage; a domain that is
        already waiting moves up one step (best-first: the more Greek sites
        link to a domain, the sooner it is checked)."""
        now = time.time()
        data = []
        for d, depth, prio, src in rows:
            sh = shard_of(d, self.nshards)
            data.append((d, "queued" if sh == self.shard else "foreign", sh, depth, prio, src, now,
                         int(already_shared)))
        waiting = self.waiting([r[0] for r in rows]) if from_greek else []
        with self.db:
            before = self.db.total_changes
            # A foreign domain whose priority improves is sent to its shard
            # again (exported=0), so the other machine learns the new priority.
            self.db.executemany(
                """INSERT INTO domains(domain, status, shard, depth, priority, source, discovered_at, exported)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(domain) DO UPDATE SET
                       depth=excluded.depth, priority=excluded.priority, source=excluded.source,
                       exported=MIN(domains.exported, excluded.exported)
                   WHERE domains.status IN ('queued', 'foreign') AND excluded.priority < domains.priority""",
                data)
            added = self.db.total_changes - before
            if waiting:
                self.db.executemany(
                    """UPDATE domains SET priority = priority - 1, exported = 0
                       WHERE domain = ? AND status IN ('queued', 'foreign') AND priority > ?""",
                    [(d, BOOST_FLOOR) for d in waiting])
        return added

    def waiting(self, domains: list[str]) -> list[str]:
        """The domains among these that are already queued or foreign."""
        out = []
        for i in range(0, len(domains), 500):
            chunk = domains[i:i + 500]
            out += [r[0] for r in self.db.execute(
                f"SELECT domain FROM domains WHERE status IN ('queued', 'foreign') "
                f"AND domain IN ({','.join('?' * len(chunk))})", chunk)]
        return out

    def reset_working(self) -> int:
        with self.db:
            return self.db.execute("UPDATE domains SET status='queued' WHERE status='working'").rowcount

    def claim(self, n: int) -> list[tuple[str, int]]:
        rows = self.db.execute(
            "SELECT domain, depth FROM domains WHERE status='queued' ORDER BY priority LIMIT ?",
            (n,)).fetchall()
        with self.db:
            self.db.executemany(
                "UPDATE domains SET status='working', attempts=attempts+1 WHERE domain=?",
                [(r[0],) for r in rows])
        return rows

    def finish(self, domain: str, r: "Result") -> None:
        c = r.check
        sh = c.shares if c else {}
        with self.db:
            self.db.execute(
                """UPDATE domains SET status=?, checked_at=?, homepage_url=?, final_url=?,
                       http_status=?, encoding=?, share=?, share_joined=?, share_visible=?,
                       share_naive=?, greek_words=?, words=?, title=?, html_lang=?, error=?,
                       compliance=? WHERE domain=?""",
                (r.status, time.time(), r.homepage_url, r.final_url, r.http_status, r.encoding,
                 sh.get("spaced"), sh.get("joined"), sh.get("visible"), sh.get("naive"),
                 c.greek_words if c else None, c.words if c else None,
                 (c.title or None) if c else None, (c.lang or None) if c else None,
                 r.error, json.dumps(r.compliance, ensure_ascii=False) if r.compliance else None,
                 domain))
            if r.status == "greek" and c is not None:
                self.db.execute("INSERT OR REPLACE INTO texts VALUES (?, ?)",
                                (domain, zlib.compress(c.text.encode("utf-8"), 6)))

    def stats(self) -> dict:
        return dict(self.db.execute("SELECT status, COUNT(*) FROM domains GROUP BY status"))

    def source_of(self, domain: str) -> str:
        r = self.db.execute("SELECT source FROM domains WHERE domain=?", (domain,)).fetchone()
        return (r[0] or "") if r else ""

    # -- two-machine exchange ------------------------------------------------
    def export_foreign(self, exchange_dir: str) -> int:
        rows = self.db.execute(
            "SELECT domain, shard, depth, priority, source FROM domains "
            "WHERE status='foreign' AND exported=0").fetchall()
        if not rows:
            return 0
        stamp = time.strftime("%Y%m%d-%H%M%S")
        by_target: dict[int, list] = {}
        for r in rows:
            by_target.setdefault(r[1], []).append(r)
        for target, items in by_target.items():
            d = os.path.join(exchange_dir, f"to-shard{target}")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"from-shard{self.shard}-{stamp}.tsv")
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                for dom, _, depth, prio, src in items:
                    f.write(f"{dom}\t{depth}\t{prio}\t{src or ''}\n")
            os.replace(path + ".tmp", path)  # appears complete, never half-written
        with self.db:
            self.db.executemany("UPDATE domains SET exported=1 WHERE domain=?", [(r[0],) for r in rows])
        return len(rows)

    def import_exchange(self, exchange_dir: str) -> int:
        d = os.path.join(exchange_dir, f"to-shard{self.shard}")
        done = {r[0] for r in self.db.execute("SELECT name FROM imported_files")}
        total = 0
        for path in sorted(glob.glob(os.path.join(d, "*.tsv"))):
            name = os.path.basename(path)
            if name in done:
                continue
            rows = []
            with open(path, encoding="utf-8") as f:
                for line in f:
                    p = line.rstrip("\n").split("\t")
                    if len(p) >= 3 and p[0]:
                        rows.append((p[0], int(p[1]), int(p[2]), p[3] if len(p) > 3 else ""))
            total += self.enqueue(rows)
            with self.db:
                self.db.execute("INSERT INTO imported_files VALUES (?, ?)", (name, time.time()))
        return total

    def write_domains(self, path: str) -> int:
        rows = self.db.execute("SELECT domain FROM domains WHERE status='greek' ORDER BY domain").fetchall()
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(r[0] + "\n" for r in rows)
        return len(rows)

    def export_csv(self, path: str) -> int:
        cur = self.db.execute(
            """SELECT domain, status, share, share_joined, share_visible, share_naive, greek_words,
                      words, homepage_url, final_url, http_status, encoding, title, html_lang,
                      depth, source, datetime(checked_at, 'unixepoch'), error
               FROM domains WHERE status IN ('greek','not_greek','blank','blocked','opted_out','down')
               ORDER BY status, share DESC""")
        cols = [c[0] for c in cur.description]
        rows = cur.fetchall()
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(cols)
            w.writerows(rows)
        return len(rows)


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------
class FetchError(Exception):
    pass


META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w-]+)", re.I)
HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([\w-]+)", re.I)
# <meta http-equiv="refresh" content="0;URL=https://www.example.gr/">, attributes in either order
META_REFRESH = re.compile(r"<meta\b(?=[^>]*http-equiv\s*=\s*[\"']?refresh)[^>]*?content\s*=\s*"
                          r"(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", re.I)
REFRESH_CONTENT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:[;,]\s*(?:url\s*=\s*)?[\"']?([^\"'\s]+))?", re.I)


def meta_refresh_target(html: str, base_url: str, max_delay: float = 5.0) -> str | None:
    """URL a quick <meta http-equiv="refresh"> sends the browser to, or None.
    Slow refreshes (a news page reloading itself every few minutes) are ignored."""
    m = META_REFRESH.search(html[:20000])
    if not m:
        return None
    c = REFRESH_CONTENT.match(html_lib.unescape(next(g for g in m.groups() if g is not None)))
    if not c or not c.group(2) or float(c.group(1)) > max_delay:
        return None
    target = urljoin(base_url, c.group(2).strip())
    return target if urlsplit(target).scheme in ("http", "https") else None
GREEK_CODECS = {"cp1253", "iso8859-7"}
WESTERN_CODECS = {"latin-1", "iso8859-1", "cp1252", "ascii", "iso8859-15"}
MOJIBAKE_RUN = re.compile("[%s-%s]{3,}" % (chr(0xC0), chr(0xFF)))
_GREEK_RUN = re.compile("[%s-%s]{3,}" % (chr(0x0370), chr(0x03FF)))


def _codec(name: str | None) -> str | None:
    if not name:
        return None
    try:
        return codecs.lookup(name.strip().strip("\"'")).name
    except LookupError:
        return None


def decode_html(body: bytes, content_type: str) -> tuple[str, str]:
    """(text, encoding used). Handles Greek sites that declare the wrong
    encoding. requests' own guess (ISO-8859-1 when undeclared) is not used."""
    if body.startswith(codecs.BOM_UTF8):
        return body[3:].decode("utf-8", "replace"), "utf-8 (BOM)"
    try:
        return body.decode("utf-8"), "utf-8"  # valid UTF-8 wins whatever the labels say
    except UnicodeDecodeError:
        pass
    m = HEADER_CHARSET.search(content_type or "")
    header = _codec(m.group(1)) if m else None
    m = META_CHARSET.search(body[:4096])
    meta = _codec(m.group(1).decode("ascii", "ignore")) if m else None
    declared = [e for e in dict.fromkeys((header, meta)) if e and e != "utf-8"]
    for enc in declared:  # a Greek label anywhere beats a Western one
        if enc in GREEK_CODECS:
            return body.decode(enc, "replace"), enc
    for enc in declared:
        try:
            text = body.decode(enc)
        except UnicodeDecodeError:
            continue
        if enc in WESTERN_CODECS and len(MOJIBAKE_RUN.findall(text)) >= 3:
            alt = body.decode("cp1253", "replace")
            if len(_GREEK_RUN.findall(alt)) >= 3:
                return alt, f"cp1253 (declared {enc}, content was Greek)"
        return text, enc
    return body.decode("cp1253", errors="replace"), "cp1253 (guessed)"


# ---------------------------------------------------------------------------
# Opt-out signals
# ---------------------------------------------------------------------------
OPTOUT_DIRECTIVES = {"noindex", "none", "noai", "noimageai"}
KEYED_DIRECTIVES = {"max-snippet", "max-image-preview", "max-video-preview",
                    "unavailable_after", "indexifembedded"}


def robots_directives(values: list[str], bot_name: str) -> set[str]:
    out, bot = set(), bot_name.lower()
    for value in values:
        agent = None
        for chunk in value.lower().split(","):
            chunk = chunk.strip()
            head, sep, rest = chunk.partition(":")
            head = head.strip()
            if sep and head not in KEYED_DIRECTIVES and " " not in head:
                agent, chunk = head, rest
            if agent in (None, "*", bot):
                out.update(chunk.split())
    return out


def tdm_rules_match(rules: list, path: str) -> dict | None:
    best, best_len = None, -1
    for r in rules if isinstance(rules, list) else []:
        if not isinstance(r, dict):
            continue
        loc = str(r.get("location", "/*")) or "/*"
        if not loc.startswith("/"):
            loc = "/" + loc
        if fnmatch.fnmatchcase(path, loc if loc.endswith("*") else loc + "*"):
            n = len(loc.rstrip("*"))
            if n > best_len:
                best, best_len = r, n
    return best


def page_optout(headers, check: Check, bot_name: str) -> tuple[str | None, bool]:
    """(opt-out reason or None, nofollow?) from HTTP headers + HTML meta."""
    if (headers.get("tdm-reservation") or "").strip() == "1":
        return "tdm-reservation HTTP header", True
    if check.meta_tdm == "1":
        return "tdm-reservation meta tag", True
    xrt = robots_directives([headers.get("X-Robots-Tag", "")], bot_name)
    meta = robots_directives(check.meta_robots, bot_name)
    for src, d in (("X-Robots-Tag", xrt), ("robots meta tag", meta)):
        hit = d & OPTOUT_DIRECTIVES
        if hit:
            return f"{src}: {','.join(sorted(hit))}", True
    return None, bool({"nofollow", "none"} & (xrt | meta))


# ---------------------------------------------------------------------------
# HTTP: polite fetching (shared by the crawler and the notebook)
# ---------------------------------------------------------------------------
class DomainLimiter:
    """At most one request per `interval` seconds per registered domain,
    across all threads."""

    # Spacing requests by when they are *sent* is not enough: the site sees
    # them when they *arrive*, and a slow first request (connection setup,
    # busy threads) followed by a fast one (reused connection) can arrive less
    # than `interval` apart. So the clock is also restarted when a response
    # comes back (`done`): the response proves the request had arrived, so the
    # next request is at least `interval` after it on the site's side too.

    def __init__(self):
        self._last: dict[str, float] = {}  # domain -> time of its latest (reserved) request
        self._lock = threading.Lock()

    def wait(self, domain: str, interval: float) -> None:
        """Block until a request to `domain` is allowed: `interval` seconds
        after the previous one (the interval of the request being made, so a
        robots.txt Crawl-delay applies from the very next request)."""
        while True:
            with self._lock:
                now = time.monotonic()
                t = self._last.get(domain, -1e9) + interval
                if t <= now:
                    self._last[domain] = now
                    if len(self._last) > 200_000:  # forget domains not touched for a minute
                        self._last = {d: v for d, v in self._last.items() if v > now - 60}
                    return
            time.sleep(t - now)  # then re-check: `done` may have moved the clock

    def done(self, domain: str) -> None:
        """A response (or error) came back: restart the domain's clock now."""
        with self._lock:
            self._last[domain] = max(self._last.get(domain, -1e9), time.monotonic())


@dataclass
class Resp:
    url: str
    status: int
    headers: requests.structures.CaseInsensitiveDict
    body: bytes


def _is_dns_error(e: Exception) -> bool:
    s = repr(e)
    return any(x in s for x in ("NameResolutionError", "Name or service not known", "getaddrinfo failed",
                                "nodename nor servname", "No address associated", "Temporary failure in name resolution"))


@dataclass
class Home:
    status: str                      # ok | blocked | opted_out | down
    homepage_url: str | None = None
    final_url: str | None = None
    http_status: int | None = None
    html: str = ""
    encoding: str | None = None
    headers: dict = field(default_factory=dict)
    robots: RobotFileParser | None = None
    interval: float = 1.05
    error: str | None = None
    compliance: dict = field(default_factory=dict)


class Fetcher:
    def __init__(self, user_agent: str, timeout: float = 15.0, max_bytes: int = 3_000_000,
                 interval: float = 1.05, verify_ssl: bool = True, proxies: dict | None = None,
                 check_tdmrep: bool = True, max_crawl_delay: float = 30.0):
        self.user_agent, self.timeout, self.max_bytes = user_agent, timeout, max_bytes
        self.interval, self.verify_ssl, self.proxies = interval, verify_ssl, proxies
        self.check_tdmrep, self.max_crawl_delay = check_tdmrep, max_crawl_delay
        self.bot_name = user_agent.split("/")[0].split()[0]
        self.limiter = DomainLimiter()
        self._local = threading.local()
        if not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    @property
    def session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            # No Accept-Language: get the page a plain request (like the
            # organizer's check) gets.
            s.headers.update({"User-Agent": self.user_agent,
                              "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"})
            s.verify = self.verify_ssl
            a = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=0)
            s.mount("http://", a)
            s.mount("https://", a)
            self._local.session = s
        return s

    def get(self, url: str, *, timeout: float | None = None, max_bytes: int | None = None,
            interval: float | None = None, max_redirects: int = 6) -> Resp:
        """GET following redirects by hand, so every hop is rate limited.
        Size-capped, with a total time limit."""
        timeout = timeout or self.timeout
        max_bytes = max_bytes or self.max_bytes
        interval = interval or self.interval
        deadline = time.monotonic() + timeout
        for _ in range(max_redirects + 1):
            dom = domain_of_url(url) or urlsplit(url).hostname or url
            self.limiter.wait(dom, interval)
            left = deadline - time.monotonic()
            if left <= 0:
                raise FetchError("timeout")
            try:
                r = self.session.get(url, timeout=(min(6.0, left), left), stream=True,
                                     allow_redirects=False, proxies=self.proxies)
            finally:
                self.limiter.done(dom)
            try:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    url = urljoin(url, r.headers["Location"])
                    continue
                chunks, size = [], 0
                if r.status_code < 400:
                    for chunk in r.iter_content(65536):
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= max_bytes:
                            break
                        if time.monotonic() > deadline:
                            raise FetchError("download too slow")
                return Resp(url, r.status_code, r.headers, b"".join(chunks)[:max_bytes])
            finally:
                r.close()
        raise FetchError("too many redirects")

    def robots(self, origin: str) -> tuple[RobotFileParser, str]:
        rp = RobotFileParser()
        r = self.get(origin + "/robots.txt", timeout=min(10.0, self.timeout), max_bytes=500_000)
        if r.status >= 500 or r.status == 429:
            rp.disallow_all = True  # RFC 9309: unreachable rules = assume full disallow
            return rp, f"HTTP {r.status} (treated as disallow)"
        if r.status >= 400:
            rp.allow_all = True
            return rp, f"none (HTTP {r.status})"
        rp.parse(r.body.decode("utf-8", "ignore").splitlines())
        return rp, "present"

    def tdmrep(self, origin: str, interval: float) -> list:
        try:
            r = self.get(origin + "/.well-known/tdmrep.json", timeout=min(10.0, self.timeout),
                         max_bytes=200_000, interval=interval)
            if r.status != 200:
                return []
            data = json.loads(r.body.decode("utf-8", "ignore"))
            return data if isinstance(data, list) else []
        except (FetchError, ValueError, requests.RequestException, OSError):
            return []

    def homepage(self, domain: str) -> Home:
        """Fetch a domain's homepage politely: robots.txt first, then the page."""
        ua = self.user_agent
        comp = {"checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "user_agent": ua}
        dead_hosts: set[str] = set()
        last_err, last_status = "unreachable", None
        for url in (f"https://{domain}/", f"http://{domain}/", f"https://www.{domain}/", f"http://www.{domain}/"):
            p = urlsplit(url)
            if p.hostname in dead_hosts:
                continue
            try:
                rp, comp["robots_txt"] = self.robots(f"{p.scheme}://{p.netloc}")
            except (FetchError, requests.RequestException, OSError, ValueError) as e:
                last_err = f"{type(e).__name__}: {e}"[:200]
                if _is_dns_error(e):
                    dead_hosts.add(p.hostname)
                continue
            if not rp.can_fetch(ua, url):
                comp["optout"] = "robots.txt disallows the homepage"
                return Home("blocked", url, error="robots.txt", compliance=comp)
            interval = min(max(self.interval, float(rp.crawl_delay(ua) or 0)), self.max_crawl_delay)
            if self.check_tdmrep:
                rules = self.tdmrep(f"{p.scheme}://{p.netloc}", interval)
                comp["tdmrep_json"] = "present" if rules else "none"
                rule = tdm_rules_match(rules, "/")
                if rule and str(rule.get("tdm-reservation")) == "1":
                    comp["optout"] = "tdmrep.json reservation"
                    return Home("opted_out", url, error="tdmrep.json", compliance=comp)
            try:
                r = self.get(url, interval=interval)
            except (FetchError, requests.RequestException, OSError, ValueError) as e:
                last_err = f"{type(e).__name__}: {e}"[:200]
                continue
            if r.status >= 400:
                last_err, last_status = f"HTTP {r.status}", r.status
                continue
            ctype = r.headers.get("Content-Type", "")
            if ctype and "html" not in ctype.lower() and "xml" not in ctype.lower():
                last_err, last_status = f"not html ({ctype[:40]})", r.status
                continue
            text, enc = decode_html(r.body, ctype)
            # A page that only sends the browser elsewhere on the same site with
            # <meta http-equiv="refresh"> (e.g. ened.gr -> www.ened.gr): judge the
            # page a visitor ends up on. At most 2 hops, rate limited, robots respected.
            for _ in range(2):
                target = meta_refresh_target(text, r.url)
                if (not target or domain_of_url(target) != domain
                        or target.split("#")[0].rstrip("/") == r.url.split("#")[0].rstrip("/")):
                    break
                t = urlsplit(target)
                try:
                    if t.netloc != urlsplit(r.url).netloc:
                        rp2, _ = self.robots(f"{t.scheme}://{t.netloc}")
                        if not rp2.can_fetch(ua, target):
                            break
                        rp = rp2
                    r2 = self.get(target, interval=interval)
                except (FetchError, requests.RequestException, OSError, ValueError):
                    break
                ctype2 = r2.headers.get("Content-Type", "")
                if r2.status >= 400 or (ctype2 and "html" not in ctype2.lower()
                                        and "xml" not in ctype2.lower()):
                    break
                r, ctype = r2, ctype2
                text, enc = decode_html(r.body, ctype)
                comp["meta_refresh"] = r.url
            return Home("ok", url, r.url, r.status, text, enc, dict(r.headers), rp, interval,
                        compliance=comp)
        return Home("down", None, http_status=last_status, error=last_err, compliance=comp)


# ---------------------------------------------------------------------------
# Crawler
# ---------------------------------------------------------------------------
@dataclass
class Result:
    status: str
    check: Check | None = None
    homepage_url: str | None = None
    final_url: str | None = None
    http_status: int | None = None
    encoding: str | None = None
    error: str | None = None
    compliance: dict = field(default_factory=dict)
    new_domains: dict[str, int] = field(default_factory=dict)  # domain -> priority


@dataclass
class Config:
    workers: int = 100
    max_domains: int | None = None
    max_depth: int | None = None
    discover_pages: int = 3          # extra inner pages per Greek site, only for finding links
    min_share: float = 0.5
    strict: bool = False
    near_share: float = 0.2          # follow links from non-Greek pages at least this Greek
    max_new_per_page: int = 500
    exclude: set[str] = field(default_factory=lambda: set(DEFAULT_EXCLUDE))
    exchange_dir: str | None = None
    exchange_every: float = 600.0    # seconds


def extract_links(base: str, hrefs) -> tuple[set[str], list[str]]:
    """(external registered domains, internal page URLs) from href values."""
    external, internal = set(), []
    own = domain_of_url(base)
    for h in hrefs:
        if not h:
            continue
        h = h.strip()
        if h.startswith(("#", "mailto:", "javascript:", "tel:", "data:")):
            continue
        try:
            u = urljoin(base, h).split("#", 1)[0]
            p = urlsplit(u)
            host = p.hostname
        except ValueError:
            continue
        if p.scheme not in ("http", "https") or not host:
            continue
        d = registered_domain(host)
        if not d:
            continue
        if d == own:
            if not SKIP_EXT.search(p.path):
                internal.append(u)
        else:
            external.add(d)
    return external, internal


def links_of_page(base: str, html: str) -> tuple[set[str], list[str]]:
    try:
        doc = lxml.html.document_fromstring(html)
    except (ValueError, lxml.etree.ParserError):
        return set(), []
    return extract_links(base, doc.xpath("//a/@href"))


def priority_for(domain: str, depth: int, from_greek: bool) -> int:
    greek_tld = domain.endswith(GREEK_TLDS)
    if from_greek:
        return (5 if greek_tld else 20) + depth * 5
    return (30 if greek_tld else 100) + depth * 10


class Crawler:
    def __init__(self, cfg: Config, store: Store, fetcher: Fetcher,
                 live_csv: str | None = None, print_mode: str = "all"):
        self.cfg, self.store, self.f = cfg, store, fetcher
        self.print_mode = print_mode
        self.stop = False
        self.claimed = self.done = self.greek = self.down = 0
        self.csv = LiveCSV(live_csv) if live_csv else None

    # -- one domain (worker thread) -----------------------------------------
    def check_domain(self, domain: str, depth: int) -> Result:
        cfg, f = self.cfg, self.f
        home = f.homepage(domain)
        res = Result(home.status if home.status != "ok" else "not_greek", None, home.homepage_url,
                     home.final_url, home.http_status, home.encoding, home.error, home.compliance)
        if home.status != "ok":
            return res
        check = check_html(home.html, f.bot_name)
        res.check = check
        reason, nofollow = page_optout(home.headers, check, f.bot_name)
        if reason:
            res.status, res.error = "opted_out", reason
            res.compliance["optout"] = reason
            res.check = None  # nothing kept from an opted-out page
            return res
        if check.blank:
            res.status = "blank"
            return res
        accepted = check.accept(cfg.min_share, cfg.strict)
        res.status = "greek" if accepted else "not_greek"

        # A homepage that redirects to another domain: that domain is worth a look.
        final_dom = domain_of_url(home.final_url or "")
        if final_dom and final_dom != domain:
            res.new_domains[final_dom] = 1
        greekish = accepted or (check.share or 0) >= cfg.near_share or domain.endswith(GREEK_TLDS)
        if nofollow or not greekish or (cfg.max_depth is not None and depth + 1 > cfg.max_depth):
            return res
        external, internal = extract_links(home.final_url or home.homepage_url, check.links)
        # Extra inner pages of Greek sites, only to find more links.
        if accepted and cfg.discover_pages and internal:
            rp = home.robots
            internal = list(dict.fromkeys(internal))
            random.shuffle(internal)
            internal.sort(key=lambda u: urlsplit(u).path.count("/"))  # section pages first
            fetched = 0
            for u in internal[: cfg.discover_pages * 3]:
                if fetched >= cfg.discover_pages or self.stop:
                    break
                if rp is not None and not rp.can_fetch(f.user_agent, u):
                    continue
                try:
                    r = f.get(u, interval=home.interval)
                except (FetchError, requests.RequestException, OSError, ValueError):
                    continue
                fetched += 1
                if r.status < 400 and domain_of_url(r.url) == domain:
                    ext, _ = links_of_page(r.url, decode_html(r.body, r.headers.get("Content-Type", ""))[0])
                    external |= ext
        external -= cfg.exclude
        external.discard(domain)
        items = list(external)
        random.shuffle(items)
        for d in items[: cfg.max_new_per_page]:
            res.new_domains.setdefault(d, priority_for(d, depth + 1, accepted))
        return res

    def safe_check(self, domain: str, depth: int) -> Result:
        try:
            return self.check_domain(domain, depth)
        except Exception as e:  # one bad site must never stop the crawl
            log.debug("crash on %s", domain, exc_info=True)
            return Result("down", error=f"{type(e).__name__}: {e}"[:200])

    # -- results (main thread) ----------------------------------------------
    def handle(self, domain: str, depth: int, res: Result) -> None:
        self.store.finish(domain, res)
        self.done += 1
        self.greek += res.status == "greek"
        self.down += res.status == "down"
        if res.new_domains:
            self.store.enqueue([(d, depth + 1, p, domain) for d, p in res.new_domains.items()
                                if d not in self.cfg.exclude],
                               from_greek=res.status == "greek")
        self.report(domain, depth, res)

    def report(self, domain: str, depth: int, res: Result) -> None:
        c = res.check
        share = f"{c.share:.0%}" if c and c.share is not None else ""
        words = f"{c.words}w" if c else ""
        if self.print_mode == "all" or (self.print_mode == "greek" and res.status == "greek"):
            detail = (c.title if c else (res.error or ""))[:50]
            print(f"[{self.done:>7}] {res.status:<9} {domain[:38]:<38} {share:>5} {words:>6}  {detail}",
                  flush=True)
        if self.csv:
            sh = c.shares if c else {}
            self.csv.write([
                time.strftime("%Y-%m-%d %H:%M:%S"), domain, res.status,
                "" if c is None or c.share is None else round(c.share, 4),
                "" if sh.get("joined") is None else round(sh["joined"], 4),
                c.greek_words if c else "", c.words if c else "",
                res.homepage_url or "", res.final_url or "", res.http_status or "",
                res.encoding or "", (c.title if c else "") or "", self.store.source_of(domain),
                depth, len(res.new_domains), res.error or ""])

    # -- main loop ----------------------------------------------------------
    def exchange(self) -> None:
        d = self.cfg.exchange_dir
        if not d:
            return
        try:
            out = self.store.export_foreign(d)
            inn = self.store.import_exchange(d)
            if out or inn:
                log.info("exchange: sent %d domains to the other shard(s), received %d", out, inn)
        except OSError as e:
            log.warning("exchange folder problem: %s", e)

    def run(self) -> None:
        n = self.store.reset_working()
        if n:
            log.info("resuming: re-queued %d unfinished domains", n)
        self.exchange()
        t0 = last_report = last_exchange = time.time()
        pool = ThreadPoolExecutor(max_workers=self.cfg.workers, thread_name_prefix="crawl")
        running: dict[Future, tuple[str, int]] = {}
        idle_since = None
        try:
            while True:
                try:
                    if not self.stop:
                        free = self.cfg.workers - len(running)
                        if self.cfg.max_domains is not None:
                            free = min(free, self.cfg.max_domains - self.claimed)
                        if free > 0:
                            for d, dep in self.store.claim(free):
                                self.claimed += 1
                                running[pool.submit(self.safe_check, d, dep)] = (d, dep)
                    if time.time() - last_exchange > self.cfg.exchange_every:
                        last_exchange = time.time()
                        self.exchange()
                    if not running:
                        # Nothing to do. With an exchange folder, wait for the
                        # other machine to send more (up to 30 minutes).
                        if self.stop or not self.cfg.exchange_dir or (
                                self.cfg.max_domains is not None and self.claimed >= self.cfg.max_domains):
                            break
                        idle_since = idle_since or time.time()
                        if time.time() - idle_since > 1800:
                            break
                        time.sleep(30)
                        self.exchange()
                        continue
                    idle_since = None
                    finished, _ = wait(running, timeout=2, return_when=FIRST_COMPLETED)
                    for fut in finished:
                        d, dep = running.pop(fut)
                        self.handle(d, dep, fut.result())
                    if time.time() - last_report > 60:
                        last_report = time.time()
                        s = self.store.stats()
                        rate = self.done / max(time.time() - t0, 1) * 3600
                        log.info("progress: %d checked (%.0f/hour), %d Greek this run | totals: "
                                 "greek=%d queued=%d not_greek=%d down=%d foreign=%d",
                                 self.done, rate, self.greek, s.get("greek", 0), s.get("queued", 0),
                                 s.get("not_greek", 0), s.get("down", 0), s.get("foreign", 0))
                except KeyboardInterrupt:
                    if self.stop:
                        raise
                    log.warning("stopping: finishing %d in-flight domains (Ctrl-C again to quit now)",
                                len(running))
                    self.stop = True
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            self.exchange()
            if self.csv:
                self.csv.close()
        log.info("finished: %d checked, %d Greek this run. Totals: %s", self.done, self.greek,
                 self.store.stats())


class LiveCSV:
    COLUMNS = ["checked_at", "domain", "result", "greek_share", "greek_share_joined", "greek_words",
               "words", "homepage_url", "final_url", "http_status", "encoding", "title",
               "found_via", "depth", "new_domains_found", "error"]

    def __init__(self, path: str):
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        self.f = open(path, "a", newline="", encoding="utf-8-sig" if new else "utf-8")
        self.w = csv.writer(self.f)
        if new:
            self.w.writerow(self.COLUMNS)
            self.f.flush()

    def write(self, row: list) -> None:
        self.w.writerow(row)
        self.f.flush()

    def close(self) -> None:
        self.f.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def read_domains(path: str) -> list[str]:
    """One domain or URL per line (# comments allowed) -> registered domains."""
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip().split("\t")[0]
            if not line:
                continue
            url = line if "://" in line else f"http://{line}"
            d = domain_of_url(url)
            if d:
                out.append(d)
    return list(dict.fromkeys(out))


def parse_shard(s: str) -> tuple[int, int]:
    i, n = s.split("/")
    i, n = int(i), int(n)
    if not 0 <= i < n:
        raise argparse.ArgumentTypeError("shard must look like 0/2 or 1/2")
    return i, n


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Find Greek websites (Assignment 2, part A).")
    ap.add_argument("--db", default="greek_sites.db", help="SQLite file (default: %(default)s)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("crawl", help="crawl (resumes automatically)")
    c.add_argument("--seeds", action="append", default=[], help="file with domains/URLs, one per line (repeatable)")
    c.add_argument("--shard", type=parse_shard, default=(0, 1), help="this machine's part, e.g. 0/2 (default 0/1)")
    c.add_argument("--exchange-dir", help="shared folder for handing domains to the other machine(s)")
    c.add_argument("--workers", type=int, default=100, help="domains checked in parallel (default 100)")
    c.add_argument("--max-domains", type=int, help="stop after this many domains (for a test run)")
    c.add_argument("--max-depth", type=int, help="max link hops from the seeds")
    c.add_argument("--discover-pages", type=int, default=3,
                   help="extra inner pages fetched on Greek sites to find links (default 3)")
    c.add_argument("--min-share", type=float, default=0.5, help="Greek share needed (default 0.5)")
    c.add_argument("--strict", action="store_true",
                   help="require the share in all 4 text-extraction variants, not just the spaced one")
    c.add_argument("--timeout", type=float, default=15.0)
    c.add_argument("--no-tdmrep", action="store_true", help="skip the tdmrep.json check (one request less per site)")
    c.add_argument("--no-verify-ssl", action="store_true", help="accept invalid TLS certificates")
    c.add_argument("--user-agent", default="GreekSiteFinder/1.0 (+https://github.com/nikos-christodoulou/Greek-Web-Crawling)",
                   help="put a contact URL/email here")
    c.add_argument("--exclude", help="file with extra domains to skip")
    c.add_argument("--csv", default="visited_sites.csv", help="live CSV of every site checked ('' = off)")
    c.add_argument("--print", dest="print_mode", choices=["all", "greek", "none"], default="all")

    sub.add_parser("stats", help="counts by status")
    d = sub.add_parser("domains", help="write the Greek domains, one per line")
    d.add_argument("out", nargs="?", default="domains.txt")
    e = sub.add_parser("export", help="CSV of every domain checked")
    e.add_argument("out", nargs="?", default="all_checked.csv")
    r = sub.add_parser("retry", help="re-queue 'down' domains (checked at most N times) for another try")
    r.add_argument("--max-attempts", type=int, default=1)
    rs = sub.add_parser("rescore", help="mark checked 'not_greek' sites whose stored share reaches "
                                        "--min-share as 'greek' (after the rule changed)")
    rs.add_argument("--min-share", type=float, default=0.5)
    r.add_argument("--error", help="only domains whose error starts with this text, re-queued at their "
                                   "original priority (e.g. AssertionError, after a bug fix)")
    r.add_argument("--transient", action="store_true",
                   help="only failures a second try can fix: timeouts, refused/reset connections, "
                        "HTTP 5xx and 429. Not expired domains (DNS), HTTP 4xx or certificate errors")
    r.add_argument("--blank", action="store_true",
                   help="re-queue the 'blank' domains instead (after meta-refresh following was added)")

    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("urllib3", "requests", "tldextract", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    shard, nshards = getattr(a, "shard", (0, 1))
    store = Store(a.db, shard, nshards)
    if a.cmd == "stats":
        s = store.stats()
        for k in sorted(s):
            print(f"{k:10} {s[k]}")
        return
    if a.cmd == "domains":
        print(f"wrote {store.write_domains(a.out)} Greek domains to {a.out}")
        return
    if a.cmd == "export":
        print(f"wrote {store.export_csv(a.out)} rows to {a.out}")
        return
    if a.cmd == "rescore":
        with store.db:
            n = store.db.execute("UPDATE domains SET status='greek' "
                                 "WHERE status='not_greek' AND share>=?", (a.min_share,)).rowcount
        print(f"{n} domains are now greek")
        return
    if a.cmd == "retry":
        with store.db:
            if a.transient:  # original priority: these are often good sites
                n = store.db.execute(
                    "UPDATE domains SET status='queued' WHERE status='down' AND ("
                    " ((error LIKE 'ConnectionError%' OR error LIKE 'ConnectTimeout%' OR error LIKE 'ReadTimeout%'"
                    "   OR error LIKE 'FetchError%' OR error LIKE 'ChunkedEncodingError%')"
                    "  AND error NOT LIKE '%NameResolution%' AND error NOT LIKE '%nodename%')"
                    " OR error LIKE 'HTTP 5%' OR error = 'HTTP 429')").rowcount
            elif a.blank:
                n = store.db.execute("UPDATE domains SET status='queued' WHERE status='blank'").rowcount
            elif a.error:  # a crawler bug, not the site: retry right away, attempts don't count
                n = store.db.execute("UPDATE domains SET status='queued' "
                                     "WHERE status='down' AND error LIKE ? || '%'", (a.error,)).rowcount
            else:
                n = store.db.execute("UPDATE domains SET status='queued', priority=priority+50 "
                                     "WHERE status='down' AND attempts<=?", (a.max_attempts,)).rowcount
        print(f"re-queued {n} domains")
        return

    cfg = Config(workers=a.workers, max_domains=a.max_domains, max_depth=a.max_depth,
                 discover_pages=a.discover_pages, min_share=a.min_share, strict=a.strict,
                 exchange_dir=os.path.expanduser(a.exchange_dir) if a.exchange_dir else None)
    if a.exclude:
        cfg.exclude |= set(read_domains(a.exclude))
    if not re.search(r"@|https?://|\+", a.user_agent):
        log.warning("user agent has no contact address. Use e.g. "
                    "--user-agent 'GreekSiteFinder/1.0 (+https://github.com/nikos-christodoulou/Greek-Web-Crawling)'")
    for path in a.seeds:
        doms = [x for x in read_domains(path) if x not in cfg.exclude]
        label = "seed:" + os.path.splitext(os.path.basename(path))[0]
        # Both machines load the same seed files, so seeds are never exchanged.
        n = store.enqueue([(x, 0, 0 if x.endswith(GREEK_TLDS) else 10, label) for x in doms],
                          already_shared=True)
        log.info("seeds: %d domains from %s (%d new or re-prioritised)", len(doms), path, n)
    fetcher = Fetcher(a.user_agent, timeout=a.timeout, verify_ssl=not a.no_verify_ssl,
                      check_tdmrep=not a.no_tdmrep)
    try:
        Crawler(cfg, store, fetcher, live_csv=a.csv or None, print_mode=a.print_mode).run()
    except KeyboardInterrupt:
        log.warning("interrupted; unfinished domains will be retried next run")


if __name__ == "__main__":
    main()
