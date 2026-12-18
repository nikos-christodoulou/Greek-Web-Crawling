#!/usr/bin/env python3
"""
Page scraper for Assignment II (clustering the Greek web), Step 1.

Part 1's crawler (crawler.py) found the Greek domains and saved only each
homepage's text. Part 2 needs the text of several internal pages per domain,
for the merged list of all teams. This script does that. It reuses
crawler.py's polite fetching (robots.txt, tdmrep.json, 1 request/second per
site, opt-out checks) by importing it; crawler.py itself is not changed.

Two jobs:
  job 1  domains with no saved text from Part 1: homepage + internal pages
  job 2  domains with a saved Part 1 homepage: homepage again (only for its
         links, its fresh text is stored too) + internal pages

Everything lives in a new SQLite file (default pages.db):
  domains  one row per domain of the merged list, with its scrape status
  pages    one row per page saved: domain, url, kind, text (zlib), word counts
           kind = 'part1_home' (copied from the Part 1 databases), 'home', 'inner'

Usage:
    python scraper.py init                      # merge team_results/*.txt + copy Part 1 texts
    python scraper.py scrape --job 1            # resumes automatically; Ctrl-C to stop
    python scraper.py scrape --job 1 --max-domains 50 --print all   # a test run
    python scraper.py stats
    python scraper.py retry --job 1             # re-queue 'down' domains once more

Two machines: run `init` on both, then `scrape --shard 0/2` on one and
`scrape --shard 1/2` on the other, and combine with `merge other_pages.db`.
"""
from __future__ import annotations

import argparse
import glob
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import time
import unicodedata
import zlib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

import requests

PART_A = os.path.join(os.path.dirname(os.path.abspath(__file__)), "PartA")   # Part 1 code and databases
sys.path.insert(0, PART_A)
from crawler import (FetchError, Fetcher, decode_html, domain_of_url, extract_links,
                     page_optout, parse_shard, shard_of)
from greek_check import check_html

log = logging.getLogger("greek-scraper")

DEFAULT_UA = "GreekSiteFinder/1.0 (+https://github.com/nikos-christodoulou/Greek-Web-Crawling)"
MAX_TEXT_CHARS = 200_000  # per page; longer pages are cut (a few huge catalogue pages)

SCHEMA = """
CREATE TABLE IF NOT EXISTS domains (
    domain        TEXT PRIMARY KEY,
    sources       TEXT,             -- teams whose file lists it, ';'-separated
    job           INTEGER,          -- 1 = no Part 1 text, 2 = Part 1 homepage saved
    part1_status  TEXT,             -- status in the Part 1 databases (NULL = never checked)
    status        TEXT NOT NULL DEFAULT 'queued',
        -- queued | working | done | blank | down | blocked | opted_out | skipped
    shard         INTEGER,
    attempts      INTEGER NOT NULL DEFAULT 0,
    checked_at    REAL,
    homepage_url  TEXT,
    final_url     TEXT,
    http_status   INTEGER,
    pages_saved   INTEGER,          -- pages saved by this scraper (home + inner)
    links_found   INTEGER,          -- candidate internal links on the homepage
    error         TEXT,
    compliance    TEXT              -- JSON: robots.txt / tdmrep / opt-out record
);
CREATE INDEX IF NOT EXISTS idx_dom_queue ON domains(job, status);
CREATE TABLE IF NOT EXISTS pages (
    domain      TEXT NOT NULL,
    url         TEXT NOT NULL,
    kind        TEXT NOT NULL,      -- part1_home | home | inner
    http_status INTEGER,
    title       TEXT,
    lang        TEXT,
    words       INTEGER,
    greek_words INTEGER,
    fetched_at  REAL,
    text        BLOB,               -- zlib-compressed UTF-8, scripts/styles/tags removed
    PRIMARY KEY (domain, url)
);
CREATE INDEX IF NOT EXISTS idx_pages_domain ON pages(domain);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# ---------------------------------------------------------------------------
# Choosing internal pages
# ---------------------------------------------------------------------------
# Pages that say nothing about what the site is about, or are not pages at all.
SKIP_PATH = re.compile(
    r"(log-?in|sign-?in|sign-?up|register|my-?account|/account|/cart|basket|checkout|wishlist|"
    r"/compare|/search|/tag/|/tags/|/author/|/feed|wp-json|wp-admin|wp-login|xmlrpc|cdn-cgi|"
    r"/print|/share|cookie|privacy|gdpr|/terms|terms-|/oroi|oroi-|aporrit|/politiki|/policy|"
    r"/sitemap|/rss|/attachment|/comment|/trackback|\.php\?.*(action|replytocom)=|"
    # the same in Greek (paths are unquoted and accents removed before matching)
    r"ορο[ιυ]|πολιτικη|απορρητ|cookies|συνδεση|εγγραφη|λογαριασμο|καλαθι|ταμειο|αναζητηση)", re.I)
SKIP_QUERY = re.compile(r"(add-to-cart|add_to_wishlist|replytocom|orderby|sort|filter|"
                        r"session|sid=|utm_|lang=|page=|share=|print=)", re.I)
# A first path segment that is a language code other than Greek: an English
# (etc.) copy of the site. Used only to rank such pages last.
OTHER_LANG = re.compile(r"^/(en|de|fr|it|es|ru|tr|bg|ro|nl|pl|zh|ar|he|sq|sr|mk|en-[a-z]{2})(/|$)", re.I)
HOME_PATH = re.compile(r"^/?(index\.(php|html?|asp)|default\.aspx?|home|el|gr|el-gr)?/?$", re.I)


def plain(s: str) -> str:
    """Percent-decoded, lowercase, without accents: /%CF%8C%CF%81%CE%BF%CE%B9 -> /οροι."""
    s = unicodedata.normalize("NFD", unquote(s).lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def pick_internal(base: str, hrefs: list[str], limit: int) -> list[str]:
    """Up to `limit` internal page URLs, best first: Greek-language section
    pages with short, query-free paths. Deduplicated by host-less path."""
    _, internal = extract_links(base, hrefs)
    seen, ranked = set(), []
    for u in internal:
        p = urlsplit(u)
        path = p.path or "/"
        if HOME_PATH.match(path) and not p.query:
            continue  # the homepage again
        if SKIP_PATH.search(plain(path)) or (p.query and SKIP_QUERY.search(p.query)):
            continue
        key = (path.rstrip("/").lower(), p.query)
        if key in seen:
            continue
        seen.add(key)
        depth = path.strip("/").count("/") + 1
        ranked.append(((bool(OTHER_LANG.match(path)), bool(p.query), depth, len(u)), u))
    ranked.sort(key=lambda x: x[0])
    return [u for _, u in ranked[:limit]]


# ---------------------------------------------------------------------------
# One domain (worker thread)
# ---------------------------------------------------------------------------
@dataclass
class Page:
    url: str
    kind: str
    http_status: int
    title: str
    lang: str
    words: int
    greek_words: int
    text: str


@dataclass
class Outcome:
    status: str
    homepage_url: str | None = None
    final_url: str | None = None
    http_status: int | None = None
    error: str | None = None
    compliance: dict = field(default_factory=dict)
    links_found: int = 0
    pages: list[Page] = field(default_factory=list)


def make_page(url: str, kind: str, status: int, html: str, bot: str) -> tuple[Page, object]:
    c = check_html(html, bot, want_links=(kind == "home"))
    return Page(url, kind, status, c.title, c.lang, c.words, c.greek_words,
                c.text[:MAX_TEXT_CHARS]), c


def scrape_domain(f: Fetcher, domain: str, n_pages: int) -> Outcome:
    home = f.homepage(domain)  # robots.txt + tdmrep.json + homepage, rate limited
    out = Outcome(home.status, home.homepage_url, home.final_url, home.http_status,
                  home.error, home.compliance)
    if home.status != "ok":
        return out  # down | blocked | opted_out
    page, check = make_page(home.final_url or home.homepage_url, "home", home.http_status,
                            home.html, f.bot_name)
    reason, nofollow = page_optout(home.headers, check, f.bot_name)
    if reason:
        out.status, out.error = "opted_out", reason
        out.compliance["optout"] = reason
        return out  # nothing kept from an opted-out site
    if page.words:
        out.pages.append(page)
    if nofollow or n_pages <= 0:
        out.status = "done" if out.pages else "blank"
        return out

    base = home.final_url or home.homepage_url
    # A domain that redirects to another one (1090.gr -> goahead.com.gr) is
    # represented by the site it sends visitors to.
    site_domains = {domain, domain_of_url(base)}
    candidates = pick_internal(base, check.links, n_pages * 3)
    out.links_found = len(candidates)
    rp, saved = home.robots, 0
    for u in candidates:
        if saved >= n_pages:
            break
        if rp is not None and not rp.can_fetch(f.user_agent, u):
            continue
        try:
            r = f.get(u, interval=home.interval)
        except (FetchError, requests.RequestException, OSError, ValueError):
            continue
        ctype = r.headers.get("Content-Type", "")
        if r.status >= 400 or domain_of_url(r.url) not in site_domains or (
                ctype and "html" not in ctype.lower() and "xml" not in ctype.lower()):
            continue
        html, _ = decode_html(r.body, ctype)
        p, c = make_page(r.url, "inner", r.status, html, f.bot_name)
        if page_optout(r.headers, c, f.bot_name)[0]:
            continue  # this page asks not to be used
        if any(x.url == p.url for x in out.pages):
            continue  # redirected to a page we already have
        saved += 1
        if p.words:
            out.pages.append(p)
    out.status = "done" if out.pages else "blank"
    return out


def safe_scrape(f: Fetcher, domain: str, n_pages: int) -> Outcome:
    try:
        return scrape_domain(f, domain, n_pages)
    except Exception as e:  # one bad site must never stop the run
        log.debug("crash on %s", domain, exc_info=True)
        return Outcome("down", error=f"{type(e).__name__}: {e}"[:200])


# ---------------------------------------------------------------------------
# Storage (main thread only)
# ---------------------------------------------------------------------------
class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def stats(self) -> list[tuple]:
        return self.db.execute("SELECT job, status, COUNT(*) FROM domains "
                               "GROUP BY job, status ORDER BY job, COUNT(*) DESC").fetchall()

    def reset_working(self) -> int:
        with self.db:
            return self.db.execute("UPDATE domains SET status='queued' WHERE status='working'").rowcount

    def claim(self, job: int, n: int, shard: int, nshards: int) -> list[str]:
        rows = self.db.execute(
            "SELECT domain FROM domains WHERE job=? AND status='queued' AND shard % ? = ? "
            "ORDER BY attempts, domain LIMIT ?", (job, nshards, shard, n)).fetchall()
        ds = [r[0] for r in rows]
        if ds:
            with self.db:
                self.db.executemany("UPDATE domains SET status='working', attempts=attempts+1 "
                                    "WHERE domain=?", [(d,) for d in ds])
        return ds

    def finish(self, domain: str, o: Outcome) -> None:
        now = time.time()
        with self.db:
            self.db.execute(
                "UPDATE domains SET status=?, checked_at=?, homepage_url=?, final_url=?, http_status=?, "
                "pages_saved=?, links_found=?, error=?, compliance=? WHERE domain=?",
                (o.status, now, o.homepage_url, o.final_url, o.http_status, len(o.pages),
                 o.links_found, o.error,
                 json.dumps(o.compliance, ensure_ascii=False) if o.compliance else None, domain))
            self.db.executemany(
                "INSERT OR REPLACE INTO pages VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(domain, p.url, p.kind, p.http_status, p.title or None, p.lang or None, p.words,
                  p.greek_words, now, zlib.compress(p.text.encode("utf-8"), 6)) for p in o.pages])


# ---------------------------------------------------------------------------
# init: merged list + Part 1 texts
# ---------------------------------------------------------------------------
def team_name(path: str) -> str:
    name = os.path.splitext(os.path.basename(path))[0]
    name = re.sub(r"_domains$", "", name)
    return re.sub(r"_\d+$", "", name)  # Lastname1_Lastname2_1.txt -> one team


def norm_domain(line: str) -> str | None:
    line = line.split("#", 1)[0].strip().split("\t")[0]
    if not line:
        return None
    return domain_of_url(line if "://" in line else f"http://{line}")


FINAL_PART1 = ("greek", "not_greek", "blank", "blocked", "opted_out", "down")


def cmd_init(store: Store, teams_dir: str, part1_dbs: list[str], nshards_hint: int = 1000) -> None:
    db = store.db
    if db.execute("SELECT COUNT(*) FROM domains").fetchone()[0]:
        raise SystemExit("pages.db already has domains; init runs once (delete the file to redo it)")

    # 1. merge the teams' files
    sources: dict[str, set[str]] = {}
    lines = bad = 0
    files = sorted(glob.glob(os.path.join(teams_dir, "*.txt")))
    for path in files:
        team = team_name(path)
        with open(path, encoding="utf-8-sig") as fh:
            for line in fh:
                if not line.strip():
                    continue
                lines += 1
                d = norm_domain(line)
                if d is None:
                    bad += 1
                    continue
                sources.setdefault(d, set()).add(team)
    log.info("%d files, %d lines -> %d unique domains (%d lines not a domain)",
             len(files), lines, len(sources), bad)

    # 2. what Part 1 knows: final status and saved homepage text
    part1_status: dict[str, str] = {}
    part1_text: dict[str, tuple[bytes, str | None, int | None, int | None, str | None, str | None]] = {}
    for p in part1_dbs:
        src = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        for d, s in src.execute("SELECT domain, status FROM domains"):
            if d in sources and (s in FINAL_PART1 or d not in part1_status):
                part1_status[d] = s
        for d, t, url, words, gw, title, lang in src.execute(
                "SELECT t.domain, t.text, COALESCE(d.final_url, d.homepage_url), d.words, d.greek_words, "
                "d.title, d.html_lang FROM texts t LEFT JOIN domains d USING(domain)"):
            if d in sources:
                part1_text[d] = (t, url, words, gw, title, lang)
        src.close()

    # 3. write
    rows = []
    for d, teams in sources.items():
        s1 = part1_status.get(d)
        job = 2 if d in part1_text else 1
        status = "skipped" if s1 == "opted_out" else "queued"  # respect earlier opt-outs
        rows.append((d, ";".join(sorted(teams)), job, s1, status, shard_of(d, nshards_hint)))
    now = time.time()
    with db:
        db.executemany("INSERT INTO domains(domain, sources, job, part1_status, status, shard) "
                       "VALUES (?,?,?,?,?,?)", rows)
        db.executemany(
            "INSERT OR IGNORE INTO pages VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(d, url or f"https://{d}/", "part1_home", None, title, lang, words, gw, now, t)
             for d, (t, url, words, gw, title, lang) in part1_text.items()])
        db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [
            ("init_at", time.strftime("%Y-%m-%d %H:%M:%S")),
            ("team_files", json.dumps([os.path.basename(f) for f in files])),
            ("team_lines", str(lines)), ("bad_lines", str(bad)),
            ("part1_dbs", json.dumps(part1_dbs)), ("shard_modulus", str(nshards_hint))])
    j1 = sum(r[2] == 1 for r in rows)
    log.info("job 1 (no Part 1 text): %d domains, job 2 (Part 1 homepage saved): %d, "
             "skipped (opted out in Part 1): %d", j1, len(rows) - j1, sum(r[4] == "skipped" for r in rows))


# ---------------------------------------------------------------------------
# scrape loop
# ---------------------------------------------------------------------------
def cmd_scrape(store: Store, f: Fetcher, job: int, n_pages: int, workers: int,
               shard: int, nshards: int, max_domains: int | None, print_mode: str) -> None:
    n = store.reset_working()
    if n:
        log.info("resuming: re-queued %d unfinished domains", n)

    def on_term(*_):  # `kill PID` stops a background run like Ctrl-C does
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scrape")
    running: dict[Future, str] = {}
    stop, claimed, done, pages = False, 0, 0, 0
    counts: dict[str, int] = {}
    t0 = last = time.time()
    try:
        while True:
            try:
                if not stop:
                    free = workers - len(running)
                    if max_domains is not None:
                        free = min(free, max_domains - claimed)
                    if free > 0:
                        for d in store.claim(job, free, shard, nshards):
                            claimed += 1
                            running[pool.submit(safe_scrape, f, d, n_pages)] = d
                if not running:
                    break
                finished, _ = wait(running, timeout=2, return_when=FIRST_COMPLETED)
                for fut in finished:
                    d = running.pop(fut)
                    o = fut.result()
                    store.finish(d, o)
                    done += 1
                    pages += len(o.pages)
                    counts[o.status] = counts.get(o.status, 0) + 1
                    if print_mode == "all" or (print_mode == "done" and o.status == "done"):
                        log.info("%-9s %-40s %d pages %s", o.status, d, len(o.pages),
                                 (o.error or "")[:60] if o.status != "done" else "")
                if time.time() - last > 60:
                    last = time.time()
                    left = store.db.execute(
                        "SELECT COUNT(*) FROM domains WHERE job=? AND status IN ('queued','working') "
                        "AND shard % ? = ?", (job, nshards, shard)).fetchone()[0]
                    rate = done / max(time.time() - t0, 1) * 3600
                    log.info("progress: %d domains (%.0f/hour), %d pages, %s | %d left (~%.1f h)",
                             done, rate, pages, counts, left, left / max(rate, 1))
            except KeyboardInterrupt:
                if stop:
                    raise
                log.warning("stopping: finishing %d in-flight domains (Ctrl-C again to quit now)",
                            len(running))
                stop = True
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    log.info("finished: %d domains, %d pages this run, %s", done, pages, counts)


def cmd_merge(store: Store, other: str) -> None:
    """Take the finished domains and their pages from another machine's pages.db."""
    db = store.db
    db.execute("ATTACH DATABASE ? AS o", (other,))
    with db:
        n = db.execute(
            "UPDATE domains SET (status, attempts, checked_at, homepage_url, final_url, http_status, "
            "pages_saved, links_found, error, compliance) = (SELECT status, attempts, checked_at, "
            "homepage_url, final_url, http_status, pages_saved, links_found, error, compliance "
            "FROM o.domains x WHERE x.domain = domains.domain) "
            "WHERE status IN ('queued','working') AND domain IN "
            "(SELECT domain FROM o.domains WHERE status NOT IN ('queued','working','skipped'))").rowcount
        p = db.execute("INSERT OR IGNORE INTO pages SELECT * FROM o.pages "
                       "WHERE kind != 'part1_home'").rowcount
    db.execute("DETACH DATABASE o")
    log.info("merged %d domains and %d pages from %s", n, p, other)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Scrape internal pages for the merged domain list (Part 2).")
    ap.add_argument("--db", default="pages.db", help="SQLite file (default: %(default)s)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("init", help="merge the team files and copy the Part 1 homepage texts")
    i.add_argument("--teams", default="team_results", help="folder with the teams' .txt files")
    i.add_argument("--part1", nargs="+", default=[os.path.join(PART_A, "greek_sites_A.db"), os.path.join(PART_A, "greek_sites_B.db")],
                   help="Part 1 crawler databases (read only)")

    s = sub.add_parser("scrape", help="scrape one job (resumes automatically)")
    s.add_argument("--job", type=int, choices=[1, 2], required=True)
    s.add_argument("--pages", type=int, default=5, help="internal pages per domain (default 5)")
    s.add_argument("--workers", type=int, default=100, help="domains in parallel (default 100)")
    s.add_argument("--shard", type=parse_shard, default=(0, 1), help="this machine's part, e.g. 0/2")
    s.add_argument("--max-domains", type=int, help="stop after this many domains (test run)")
    s.add_argument("--timeout", type=float, default=15.0)
    s.add_argument("--no-tdmrep", action="store_true", help="skip the tdmrep.json check")
    s.add_argument("--no-verify-ssl", action="store_true", help="accept invalid TLS certificates")
    s.add_argument("--user-agent", default=DEFAULT_UA)
    s.add_argument("--print", dest="print_mode", choices=["all", "done", "none"], default="none")

    sub.add_parser("stats", help="domains by job and status, pages by kind")
    r = sub.add_parser("retry", help="re-queue 'down' domains of a job for one more try")
    r.add_argument("--job", type=int, choices=[1, 2], required=True)
    r.add_argument("--max-attempts", type=int, default=1, help="only domains tried at most this often")
    m = sub.add_parser("merge", help="merge another machine's pages.db into this one")
    m.add_argument("other")

    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("urllib3", "requests", "tldextract", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    store = Store(a.db)
    if a.cmd == "init":
        cmd_init(store, a.teams, a.part1)
    elif a.cmd == "stats":
        for job, status, n in store.stats():
            print(f"job {job}  {status:10} {n}")
        for kind, n, w in store.db.execute("SELECT kind, COUNT(*), SUM(words) FROM pages GROUP BY kind"):
            print(f"pages {kind:11} {n:>8} pages, {w or 0:>12} words")
    elif a.cmd == "retry":
        with store.db:
            n = store.db.execute("UPDATE domains SET status='queued' WHERE job=? AND status='down' "
                                 "AND attempts<=?", (a.job, a.max_attempts)).rowcount
        print(f"re-queued {n} domains")
    elif a.cmd == "merge":
        cmd_merge(store, a.other)
    elif a.cmd == "scrape":
        shard, nshards = a.shard
        f = Fetcher(a.user_agent, timeout=a.timeout, verify_ssl=not a.no_verify_ssl,
                    check_tdmrep=not a.no_tdmrep)
        try:
            cmd_scrape(store, f, a.job, a.pages, a.workers, shard, nshards, a.max_domains, a.print_mode)
        except KeyboardInterrupt:
            log.warning("interrupted; unfinished domains are retried next run")


if __name__ == "__main__":
    main()
