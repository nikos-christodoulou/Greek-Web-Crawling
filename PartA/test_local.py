"""Offline end-to-end test. A local server acts as an HTTP proxy serving fake
sites; the crawler runs through it. Checks the assignment's rules:
Greek check, blank pages, domains without subdomains, 1 request/second per
domain, robots.txt/opt-outs, redirects, and the two-machine exchange."""
import collections, csv, os, sqlite3, sys, tempfile, threading, time, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crawler as C

PORT = 8765
GR = "Καλώς ήρθατε στην ιστοσελίδα μας. Εδώ θα βρείτε ειδήσεις και πληροφορίες για την Ελλάδα."
EN = "Welcome to our website. Here you will find news and information about many things."


def page(body, links=(), head="", title="Τίτλος"):
    a = "".join(f'<a href="{l}">→</a> ' for l in links)
    return (f"<html><head><title>{title}</title>{head}</head><body><p>{body}</p>{a}"
            f"<script>var english = 'many english words inside a script tag';</script></body></html>")


SITES = {
    "seed.gr": {"/": page(GR, ["http://news.gr/", "http://english.com/", "http://blank.gr/",
                               "http://blocked.gr/", "http://tdm.gr/", "http://noidx.gr/",
                               "http://redirect.gr/", "http://wronghdr.gr/", "http://half.gr/",
                               "http://down.gr/", "https://www.facebook.com/x",
                               "http://blog.portal.gr/", "http://shop.portal.gr/x",
                               "/inner1", "/inner2"]),
                "/inner1": page(GR, ["http://deep.com/"]), "/inner2": page(GR, ["http://deep2.gr/"])},
    "news.gr": {"/": page(GR, ["http://seed.gr/"])},
    "english.com": {"/": page(EN, ["http://hidden.gr/"], title="Home")},     # not Greek: links not followed
    "hidden.gr": {"/": page(GR)},
    "blank.gr": {"/": "<html><head><title></title></head><body><div id='app'></div></body></html>"},
    "blocked.gr": {"/": page(GR), "/robots.txt": "User-agent: *\nDisallow: /\n"},
    "tdm.gr": {"/": page(GR), "/.well-known/tdmrep.json": '[{"location":"/*","tdm-reservation":1}]'},
    "noidx.gr": {"/": page(GR, head='<meta name="robots" content="noindex">')},
    "redirect.gr": {"/": ("redirect", "http://target.gr/")},   # homepage redirects -> counts if Greek
    "target.gr": {"/": page(GR)},
    "wronghdr.gr": {"/": ("raw", "text/html; charset=ISO-8859-1", page(GR).encode("cp1253"))},
    "half.gr": {"/": page("Γεια σου κόσμε " + "hello world here", title="")},  # 3 of 6 words -> 0.5 passes
    "portal.gr": {"/": page(GR)},                                # reached via blog./shop. subdomains
    "deep.com": {"/": page(GR)},                                 # only linked from an inner page
    "deep2.gr": {"/": page(GR)},
    "slow.gr": {"/": page(GR), "/robots.txt": "User-agent: *\nCrawl-delay: 2\n"},
}

REQUESTS = collections.defaultdict(list)  # registered domain -> request times
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlsplit(self.path)
        host = (u.hostname or self.headers.get("Host", "")).split(":")[0]
        with LOCK:
            REQUESTS[C.registered_domain(host)].append(time.monotonic())
        site = SITES.get(C.registered_domain(host), {})
        v = site.get(u.path or "/")
        if v is None:
            return self._send(404, b"nope", "text/plain")
        if isinstance(v, tuple) and v[0] == "raw":
            return self._send(200, v[2], v[1])
        if isinstance(v, tuple):
            self.send_response(302); self.send_header("Location", v[1]); self.end_headers(); return
        if u.path in ("/robots.txt", "/.well-known/tdmrep.json"):
            return self._send(200, v.encode(), "text/plain")
        self._send(200, v.encode(), "text/html; charset=utf-8")

    def _send(self, code, body, ctype):
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


def run_crawl(db, seeds, shard=(0, 1), exchange=None, csv_path=None):
    store = C.Store(db, *shard)
    store.enqueue([(d, 0, 0, "seed:test") for d in seeds])
    proxy = f"http://127.0.0.1:{PORT}"
    fetcher = C.Fetcher("TestBot/1.0 (+mailto:test@example.com)", timeout=5,
                        proxies={"http": proxy, "https": proxy})
    cfg = C.Config(workers=8, discover_pages=2, exchange_dir=exchange, exchange_every=0)
    C.Crawler(cfg, store, fetcher, live_csv=csv_path, print_mode="none").run()
    return store


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tmp = tempfile.mkdtemp()

    # ---- 1. single machine --------------------------------------------------
    db, live = os.path.join(tmp, "a.db"), os.path.join(tmp, "visited.csv")
    t0 = time.time()
    run_crawl(db, ["seed.gr", "slow.gr"], csv_path=live)
    print(f"crawl took {time.time() - t0:.1f}s")
    con = sqlite3.connect(db)
    rows = {r[0]: r[1:] for r in con.execute("SELECT domain, status, share, source FROM domains")}
    for d in sorted(rows):
        print(f"  {d:14} {rows[d]}")
    st = {d: r[0] for d, r in rows.items()}
    expect_greek = {"seed.gr", "news.gr", "redirect.gr", "target.gr", "wronghdr.gr", "half.gr",
                    "portal.gr", "deep.com", "deep2.gr", "slow.gr"}
    assert {d for d, s in st.items() if s == "greek"} == expect_greek, \
        {d for d, s in st.items() if s == "greek"} ^ expect_greek
    assert st["english.com"] == "not_greek" and "hidden.gr" not in st
    assert st["blank.gr"] == "blank"
    assert st["blocked.gr"] == "blocked" and st["tdm.gr"] == "opted_out" and st["noidx.gr"] == "opted_out"
    assert st["down.gr"] == "down"
    assert "facebook.com" not in st
    assert not any(d.startswith(("www.", "blog.", "shop.")) for d in st), "subdomains must collapse"

    # homepage text saved for every Greek domain, and only for them
    texts = {d: zlib.decompress(t).decode() for d, t in con.execute("SELECT domain, text FROM texts")}
    assert set(texts) == expect_greek and "Καλώς" in texts["seed.gr"] and "script" not in texts["seed.gr"]

    # 1 request per second per domain (and 2 s where robots.txt asks for it)
    worst = {}
    for d, ts in REQUESTS.items():
        ts.sort()
        gaps = [b - a for a, b in zip(ts, ts[1:])]
        if gaps:
            worst[d] = min(gaps)
    print("smallest gap between requests to the same domain:",
          {d: round(g, 2) for d, g in sorted(worst.items())})
    assert all(g >= 0.99 for g in worst.values()), worst
    assert worst["slow.gr"] >= 1.99, worst["slow.gr"]

    # domains list + live CSV
    out = os.path.join(tmp, "domains.txt")
    assert C.Store(db).write_domains(out) == len(expect_greek)
    with open(live, encoding="utf-8-sig") as f:
        assert len(list(csv.DictReader(f))) == len(st)

    # ---- 2. two machines (shards) + exchange folder -------------------------
    REQUESTS.clear()
    ex = os.path.join(tmp, "exchange")
    db0, db1 = os.path.join(tmp, "s0.db"), os.path.join(tmp, "s1.db")
    seeds = ["seed.gr"]
    s0 = threading.Thread(target=run_crawl, args=(db0, [d for d in seeds if C.shard_of(d, 2) == 0], (0, 2), ex))
    s1 = threading.Thread(target=run_crawl, args=(db1, [d for d in seeds if C.shard_of(d, 2) == 1], (1, 2), ex))
    # Shards with an exchange folder wait for work; stop them once both are idle.
    s0.daemon = s1.daemon = True
    s0.start(); s1.start()
    deadline = time.time() + 120
    union = set()
    while time.time() < deadline:
        time.sleep(3)
        union = set()
        for p in (db0, db1):
            if os.path.exists(p):
                union |= {r[0] for r in sqlite3.connect(p).execute("SELECT domain FROM domains WHERE status='greek'")}
        if union >= expect_greek - {"slow.gr"}:
            break
    print("two-shard Greek domains:", sorted(union))
    assert union >= expect_greek - {"slow.gr"}, (expect_greek - {"slow.gr"}) - union
    for p in (db0, db1):  # each domain checked by exactly one shard
        mine = {r[0] for r in sqlite3.connect(p).execute(
            "SELECT domain FROM domains WHERE status NOT IN ('queued','foreign')")}
        idx = 0 if p == db0 else 1
        assert all(C.shard_of(d, 2) == idx for d in mine)
    srv.shutdown()
    print("\nALL CHECKS PASSED")
    sys.stdout.flush()  # os._exit skips the flush; without it, piped output is lost
    os._exit(0)  # shard threads are still waiting on the exchange folder


main()
