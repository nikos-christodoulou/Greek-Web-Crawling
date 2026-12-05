#!/usr/bin/env python3
"""
Build big seed lists of candidate domains, so the crawler starts from
hundreds of thousands of likely-Greek domains instead of a handful.

  python seed_sources.py cc-graph -o seeds_cc.txt          # every .gr / .cy domain Common Crawl knows
  python seed_sources.py wiki -o seeds_wiki.txt            # domains linked from Greek Wikipedia
  python seed_sources.py wiki --wiki elwiktionary -o seeds_wikt.txt

The files are plain text, one domain per line; give them to the crawler with
--seeds. Both downloads stream: nothing large is stored on disk.

Sources
  cc-graph  Common Crawl's domain-level web graph: one line per domain it saw
            (crawled or linked to), "<id> <reversed domain> <hosts>". The
            Aug-Sep-Oct 2026 release has 135 million domains (~940 MB gzip).
            Newer releases: https://commoncrawl.org/web-graphs
  wiki      Wikimedia's externallinks table dump: every external link in a
            wiki. In current dumps a link's domain is stored reversed, like
            'https://gr.kathimerini.www.'; older dumps have plain URLs. Both
            are handled.
"""
from __future__ import annotations

import argparse
import collections
import gzip
import re
import sys
import time

import requests

from crawler import registered_domain

CC_BASE = "https://data.commoncrawl.org/projects/hyperlinkgraph/{r}/domain/{r}-domain-vertices.txt.gz"
DEFAULT_RELEASE = "cc-main-2026-aug-sep-oct"
WIKI_URL = "https://dumps.wikimedia.org/{w}/latest/{w}-latest-externallinks.sql.gz"
UA = {"User-Agent": "GreekSiteFinder-seeds/1.0 (university assignment)"}


def stream_gzip_lines(url_or_path: str):
    """Yield lines (bytes) of a gzip file from a URL or a local path, streaming."""
    if url_or_path.startswith(("http://", "https://")):
        r = requests.get(url_or_path, headers=UA, stream=True, timeout=60)
        r.raise_for_status()
        r.raw.decode_content = False
        src = r.raw
    else:
        src = open(url_or_path, "rb")
    with gzip.GzipFile(fileobj=src) as gz:
        for line in gz:
            yield line


def reverse_host(rev: str) -> str:
    return ".".join(reversed(rev.strip(".").split(".")))


# ---------------------------------------------------------------------------
def cc_graph(source: str, tlds: list[str], out: str) -> None:
    prefixes = tuple(f"\t{t}.".encode() for t in tlds)
    found, n, t0 = set(), 0, time.time()
    for line in stream_gzip_lines(source):
        n += 1
        if n % 5_000_000 == 0:
            print(f"  {n/1e6:.0f}M lines read, {len(found)} domains kept, {time.time()-t0:.0f}s", file=sys.stderr)
        if not any(p in line for p in prefixes):
            continue
        parts = line.decode("utf-8", "ignore").split()
        if len(parts) < 2:
            continue
        rev = parts[1]
        if not rev.startswith(tuple(f"{t}." for t in tlds)):
            continue
        d = registered_domain(reverse_host(rev))
        if d:
            found.add(d)
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(d + "\n" for d in sorted(found))
    print(f"wrote {len(found)} domains ({', '.join('.' + t for t in tlds)}) to {out}")


# ---------------------------------------------------------------------------
# 'https://gr.kathimerini.www.' (domain index) or 'http://www.example.com/path' (old)
QUOTED_URL = re.compile(rb"'((?:https?:)?//[^'\s]{1,300})'")


def domains_from_sql_line(line: bytes):
    for m in QUOTED_URL.finditer(line):
        s = m.group(1).decode("utf-8", "ignore")
        rest = s.split("//", 1)[1]
        host = re.split(r"[/:?#]", rest, maxsplit=1)[0]
        if not host:
            continue
        if host.endswith("."):          # reversed domain index: gr.kathimerini.www.
            host = reverse_host(host)
        d = registered_domain(host)
        if d:
            yield d


def wiki(wikiname: str, out: str, min_count: int, source: str | None) -> None:
    counts = collections.Counter()
    t0 = time.time()
    for i, line in enumerate(stream_gzip_lines(source or WIKI_URL.format(w=wikiname))):
        if not line.startswith(b"INSERT"):
            continue
        counts.update(set(domains_from_sql_line(line)))  # once per INSERT batch: limits bulk link farms
        if i % 50 == 0:
            print(f"  {len(counts)} domains so far, {time.time()-t0:.0f}s", file=sys.stderr)
    keep = [d for d, c in counts.most_common() if c >= min_count]
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(d + "\n" for d in keep)
    print(f"wrote {len(keep)} domains linked from {wikiname} to {out}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("cc-graph", help="all .gr/.cy domains from the Common Crawl domain graph")
    c.add_argument("--release", default=DEFAULT_RELEASE, help="web graph release (default: %(default)s)")
    c.add_argument("--source", help="local path or URL of a *-domain-vertices.txt.gz (overrides --release)")
    c.add_argument("--tld", nargs="+", default=["gr", "cy"], help="top-level domains to keep (default: gr cy)")
    c.add_argument("-o", "--out", default="seeds_cc.txt")
    w = sub.add_parser("wiki", help="domains linked from a Wikimedia wiki (default: Greek Wikipedia)")
    w.add_argument("--wiki", default="elwiki", help="elwiki, elwiktionary, elwikinews, ... (default: elwiki)")
    w.add_argument("--source", help="local path or URL of an *-externallinks.sql.gz (overrides --wiki)")
    w.add_argument("--min-count", type=int, default=1, help="keep domains linked at least this often")
    w.add_argument("-o", "--out", default="seeds_wiki.txt")
    a = ap.parse_args(argv)
    if a.cmd == "cc-graph":
        cc_graph(a.source or CC_BASE.format(r=a.release), a.tld, a.out)
    else:
        wiki(a.wiki, a.out, a.min_count, a.source)


if __name__ == "__main__":
    main()
