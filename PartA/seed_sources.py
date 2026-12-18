#!/usr/bin/env python3
"""
Build big seed lists of candidate domains, so the crawler starts from
hundreds of thousands of likely-Greek domains instead of a handful.

  python seed_sources.py corpus fineweb2 -o src/seeds_fineweb2.txt   # domains of Greek pages (FineWeb-2)
  python seed_sources.py corpus hplt -o src/seeds_hplt.txt           # domains of Greek pages (HPLT 2.0)
  python seed_sources.py wikidata -o src/seeds_wikidata.txt          # official websites tied to Greece/Cyprus
  python seed_sources.py cc-graph -o src/seeds_cc.txt                # every .gr / .cy domain Common Crawl knows
  python seed_sources.py wiki -o src/seeds_wiki.txt                  # domains linked from Greek Wikipedia
  python seed_sources.py wiki --wiki elwiktionary -o src/seeds_wikt.txt
  python seed_sources.py list SOMEFILE.txt.xz --tld gr cy -o src/seeds_x.txt   # any domain/URL list

The files are plain text, one domain per line (corpus and wikidata add a
tab and a count, which the crawler ignores); give them to the crawler with
--seeds. Downloads stream or read single columns: nothing large is stored
on disk.

Sources
  corpus    Greek-language web corpora on Hugging Face. Every page in them was
            identified as Greek, and every page keeps its URL, so their domains
            include Greek sites on .com, .eu, .net... that no TLD filter finds.
            Only the URL column is downloaded (Parquet column reads).
              fineweb2  HuggingFaceFW/fineweb-2, ell_Grek (~44M pages, 2013-2024 Common Crawl)
              hplt      HPLT/HPLT2.0_cleaned, ell_Grek_* (Internet Archive + Common Crawl)
            Output is sorted by number of Greek pages per domain, most first.
            Tip: `huggingface-cli login` (free account) avoids rate limits.
  wikidata  Wikidata items with an official website (P856) and country Greece
            or Cyprus, or Greek citizenship, or Greek language.
  cc-graph  Common Crawl's domain-level web graph: one line per domain it saw
            (crawled or linked to), "<id> <reversed domain> <hosts>". The
            Aug-Sep-Oct 2026 release has 135 million domains (~940 MB gzip).
            Newer releases: https://commoncrawl.org/web-graphs
  list      Any list of domains or URLs (plain, .gz or .xz), e.g. the Domains
            Project's Greece file (github.com/tb0hdan/domains, data/greece/).
  wiki      Wikimedia's externallinks table dump: every external link in a
            wiki. In current dumps a link's domain is stored reversed, like
            'https://gr.kathimerini.www.'; older dumps have plain URLs. Both
            are handled.
"""
from __future__ import annotations

import argparse
import collections
import gzip
import os
import re
import sys
import time

import requests

from crawler import registered_domain

CC_BASE = "https://data.commoncrawl.org/projects/hyperlinkgraph/{r}/domain/{r}-domain-vertices.txt.gz"
DEFAULT_RELEASE = "cc-main-2026-aug-sep-oct"
WIKI_URL = "https://dumps.wikimedia.org/{w}/latest/{w}-latest-externallinks.sql.gz"
UA = {"User-Agent": "GreekSiteFinder-seeds/1.0 (+https://github.com/nikos-christodoulou/Greek-Web-Crawling)"}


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
# Old dumps: 'http://www.example.com/path' anywhere in a row.
QUOTED_URL = re.compile(rb"'((?:https?:)?//[^'\s]{1,300})'")
# Current dumps: (el_id, el_from, 'https://gr.kathimerini.www.', '/path'): the
# domain is stored reversed, and the rest of the URL in a separate column.
SQL_STR = rb"'((?:[^'\\]|\\.)*)'"
ROW = re.compile(rb"\(\d+,\d+," + SQL_STR + rb"," + SQL_STR + rb"\)")
# Citations often point to an archived copy; the site we want is inside it:
# web.archive.org/web/2015/http://www.example.gr/page -> example.gr
ARCHIVED = re.compile(r"^(?:[\w-]+\.)*(?:archive\.org/web|archive\.(?:ph|is|today|li|vn|fo|md))"
                      r"/[^/]+/(.+)$", re.IGNORECASE)


def host_of(url: str) -> str:
    """'http://www.x.gr/a?b' or 'www.x.gr/a' -> 'www.x.gr'."""
    return re.split(r"[/:?#]", url.split("//", 1)[-1], maxsplit=1)[0]


def domain_of_link(host_and_path: str) -> str | None:
    """The domain a link points to, looking inside web-archive links."""
    m = ARCHIVED.match(host_and_path)
    if m:
        host_and_path = m.group(1)
    host = host_of(host_and_path)
    return registered_domain(host) if host else None


def domains_from_sql_line(line: bytes):
    rows = ROW.findall(line)
    if rows:  # current layout
        for dom_index, path in rows:
            s = dom_index.decode("utf-8", "ignore")
            if "//" not in s:
                continue
            host = s.split("//", 1)[1].split(":")[0]
            if host.endswith("."):  # reversed domain index: gr.kathimerini.www.
                host = reverse_host(host)
            d = domain_of_link(host + path.decode("utf-8", "ignore"))
            if d:
                yield d
        return
    for m in QUOTED_URL.finditer(line):  # old layout: full URLs
        rest = m.group(1).decode("utf-8", "ignore").split("//", 1)[1]
        host = host_of(rest)
        if host.endswith("."):  # a reversed domain in a row the pattern missed
            rest = reverse_host(host)
        d = domain_of_link(rest)
        if d:
            yield d


def wiki(wikiname: str, out: str, min_count: int, source: str | None) -> None:
    # Two dump layouts: older dumps put thousands of rows on one long
    # "INSERT ... VALUES (...),(...);" line; current dumps put "INSERT ... VALUES"
    # on its own line and then one "(id,from,'url','path')," row per line. So
    # every line is scanned. A domain counts once per line: once per link in
    # the new layout, once per batch in the old one.
    counts = collections.Counter()
    t0 = time.time()
    for i, line in enumerate(stream_gzip_lines(source or WIKI_URL.format(w=wikiname))):
        if line.startswith((b"(", b"INSERT")):
            counts.update(set(domains_from_sql_line(line)))
        if i % 1_000_000 == 0:
            print(f"  {i/1e6:.0f}M lines, {len(counts)} domains so far, {time.time()-t0:.0f}s", file=sys.stderr)
    keep = [d for d, c in counts.most_common() if c >= min_count]
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(d + "\n" for d in keep)
    print(f"wrote {len(keep)} domains linked from {wikiname} to {out}")


# ---------------------------------------------------------------------------
CORPORA = {
    # name: (glob of Parquet files; local globs also work, for testing)
    "fineweb2": "hf://datasets/HuggingFaceFW/fineweb-2/data/ell_Grek/*/*.parquet",
    "fineweb2-removed": "hf://datasets/HuggingFaceFW/fineweb-2/data/ell_Grek_removed/*/*.parquet",
    "hplt": "hf://datasets/HPLT/HPLT2.0_cleaned/ell_Grek_*/*.parquet",
}
URL_COLUMNS = ("url", "u", "URL", "source_url")


def corpus(pattern: str, out: str, workers: int, min_count: int, limit: int | None) -> None:
    """Count Greek pages per registered domain, reading only the URL column."""
    import concurrent.futures as cf
    import threading

    import fsspec
    import pyarrow.parquet as pq

    if pattern.startswith("hf://"):
        from huggingface_hub import HfFileSystem
        fs, glob_pat = HfFileSystem(), pattern[len("hf://"):]
    else:
        fs, glob_pat = fsspec.filesystem("file"), pattern
    files = sorted(fs.glob(glob_pat))[:limit]
    if not files:
        sys.exit(f"no files match {pattern}")
    print(f"{len(files)} Parquet files", file=sys.stderr)
    counts = collections.Counter()
    lock, done, t0 = threading.Lock(), [0], time.time()
    cache: dict[str, str | None] = {}  # host -> registered domain (hosts repeat a lot)

    def one(path: str) -> None:
        local = collections.Counter()
        for attempt in range(4):
            try:
                with fs.open(path, "rb", block_size=8 * 1024 * 1024) as fh:
                    pf = pq.ParquetFile(fh)
                    col = next((c for c in URL_COLUMNS if c in pf.schema_arrow.names), None)
                    if col is None:
                        raise ValueError(f"no URL column in {path}: {pf.schema_arrow.names}")
                    for batch in pf.iter_batches(columns=[col], batch_size=200_000):
                        for u in batch.column(0).to_pylist():
                            if not u:
                                continue
                            host = re.split(r"[/:?#]", u.split("//", 1)[-1], maxsplit=1)[0].lower()
                            d = cache.get(host)
                            if d is None and host not in cache:
                                d = cache[host] = registered_domain(host)
                            if d:
                                local[d] += 1
                break
            except Exception as e:  # network hiccup: retry with backoff
                if attempt == 3:
                    print(f"  giving up on {path}: {e}", file=sys.stderr)
                    return
                time.sleep(5 * (attempt + 1))
                local.clear()
        with lock:
            counts.update(local)
            done[0] += 1
            print(f"  {done[0]}/{len(files)} files, {len(counts)} domains, {time.time()-t0:.0f}s",
                  file=sys.stderr)

    with cf.ThreadPoolExecutor(workers) as pool:
        list(pool.map(one, files))
    keep = [(d, c) for d, c in counts.most_common() if c >= min_count]
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(f"{d}\t{c}\n" for d, c in keep)
    print(f"wrote {len(keep)} domains (with their number of Greek pages) to {out}")


# ---------------------------------------------------------------------------
WIKIDATA_QUERY = """
SELECT DISTINCT ?site WHERE {
  { ?item wdt:P17 ?c . VALUES ?c { wd:Q41 wd:Q229 } }        # country: Greece, Cyprus
  UNION { ?item wdt:P27 ?c . VALUES ?c { wd:Q41 wd:Q229 } }  # citizenship
  UNION { ?item wdt:P407 ?l . VALUES ?l { wd:Q9129 wd:Q36510 } }  # language of work: Greek
  UNION { ?item wdt:P495 ?c . VALUES ?c { wd:Q41 wd:Q229 } }  # country of origin
  ?item wdt:P856 ?site .
}"""


def wikidata(out: str) -> None:
    r = requests.post("https://query.wikidata.org/sparql", data={"query": WIKIDATA_QUERY},
                      headers={**UA, "Accept": "text/csv"}, timeout=300)
    r.raise_for_status()
    found = collections.Counter()
    for line in r.text.splitlines()[1:]:
        u = line.strip().strip('"')
        host = re.split(r"[/:?#]", u.split("//", 1)[-1], maxsplit=1)[0]
        d = registered_domain(host)
        if d:
            found[d] += 1
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(f"{d}\t{c}\n" for d, c in found.most_common())
    print(f"wrote {len(found)} domains from Wikidata official websites to {out}")


# ---------------------------------------------------------------------------
def any_list(source: str, tlds: list[str] | None, out: str) -> None:
    import lzma
    if source.startswith(("http://", "https://")):
        r = requests.get(source, headers=UA, stream=True, timeout=60)
        r.raise_for_status()
        raw = r.raw
    else:
        raw = open(source, "rb")
    if source.endswith(".xz"):
        fh = lzma.open(raw)
    elif source.endswith(".gz"):
        fh = gzip.GzipFile(fileobj=raw)
    else:
        fh = raw
    found = set()
    suffixes = tuple("." + t for t in tlds) if tlds else None
    for line in fh:
        s = line.decode("utf-8", "ignore").strip().split()[0] if line.strip() else ""
        if not s or s.startswith("#"):
            continue
        host = re.split(r"[/:?#]", s.split("//", 1)[-1], maxsplit=1)[0]
        d = registered_domain(host)
        if d and (suffixes is None or d.endswith(suffixes)):
            found.add(d)
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(d + "\n" for d in sorted(found))
    print(f"wrote {len(found)} domains to {out}")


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
    p = sub.add_parser("corpus", help="domains of Greek pages in a web corpus (fineweb2, hplt)")
    p.add_argument("name", help=f"one of {', '.join(CORPORA)}, or a Parquet glob (hf://... or local)")
    p.add_argument("--workers", type=int, default=8, help="files read in parallel (default 8)")
    p.add_argument("--min-count", type=int, default=1, help="keep domains with at least this many Greek pages")
    p.add_argument("--limit", type=int, help="only the first N files (for a quick test)")
    p.add_argument("-o", "--out", default="seeds_corpus.txt")
    q = sub.add_parser("wikidata", help="official websites of Greek/Cypriot things on Wikidata")
    q.add_argument("-o", "--out", default="seeds_wikidata.txt")
    l = sub.add_parser("list", help="normalise any domain/URL list (plain, .gz, .xz; file or URL)")
    l.add_argument("source")
    l.add_argument("--tld", nargs="*", help="keep only these endings, e.g. gr cy")
    l.add_argument("-o", "--out", default="seeds_list.txt")
    a = ap.parse_args(argv)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)  # e.g. -o src/seeds_cc.txt
    if a.cmd == "corpus":
        corpus(CORPORA.get(a.name, a.name), a.out, a.workers, a.min_count, a.limit)
    elif a.cmd == "wikidata":
        wikidata(a.out)
    elif a.cmd == "list":
        any_list(a.source, a.tld, a.out)
    elif a.cmd == "cc-graph":
        cc_graph(a.source or CC_BASE.format(r=a.release), a.tld, a.out)
    elif a.cmd == "wiki":
        wiki(a.wiki, a.out, a.min_count, a.source)


if __name__ == "__main__":
    main()
