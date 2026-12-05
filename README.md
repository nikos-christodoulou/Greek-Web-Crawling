# Greek Website Crawl (Assignment 2, part A)

Finds as many Greek websites as possible. A website is a domain (`news.gr` for `www.news.gr` and `blog.news.gr`), and it is Greek when **at least 50% of the words on its homepage are Greek**.

| file | what it is |
|---|---|
| `greek_check.py` | the Section 1 rule. Both the crawler and the notebook use it |
| `crawler.py` | the crawler (threads, SQLite queue, resumable, two-machine split) |
| `seed_sources.py` | builds big seed lists: domains of Greek-language pages in FineWeb-2/HPLT (finds Greek sites on `.com`, `.eu`…), every `.gr`/`.cy` domain in Common Crawl, domains linked from Greek Wikipedia, and official websites on Wikidata |
| `seeds.txt` | a small hand-made seed list (news, universities, directories) |
| `notebook.ipynb` | final list → `domains.txt`, sample with seed, re-check, N/n/k/P/Score, report figures |
| `test_local.py` | offline end-to-end test with fake sites (`python test_local.py`) |

## How the crawler works

For each domain:
1. It fetches **robots.txt**, then the **homepage**, trying `https://domain/`, `http://domain/`, `https://www.domain/` and `http://www.domain/` in that order. Redirects are followed one hop at a time.
2. It runs the **Greek check** on the homepage:
   - remove `<script>` and `<style>`, then all tags;
   - a word is a run of letters of any alphabet;
   - a Greek word has all its letters in U+0370–03FF or U+1F00–1FFF;
   - share = Greek words ÷ all words.

   Homepages with no words are recorded as `blank` and never listed.
3. **Greek → on the list.** Its homepage text is saved for the sample.
4. **Links to other domains are queued:**
   - from the homepage of every Greek site, plus up to 3 inner pages fetched only to find links;
   - from non-Greek pages only if they are at least 20% Greek or are `.gr`/`.cy`.

   Queue order: `.gr`/`.cy` first, then links found on Greek sites, then the rest.

How it protects accuracy (k/n multiplies the whole score):
- **Same rule as the organizer.** Acceptance uses exactly the Section 1 rule, applied to the homepage only.
- **Robust to how tags are removed.** "Remove all tags" can be coded in two common ways: joining the text pieces with spaces (`get_text(" ")`) or with nothing (`get_text()`, `text_content()`). Without spaces, adjacent words merge, so `<li>Αρχική</li><li>About</li>` becomes one mixed word. A site is accepted only if it is ≥ 50% Greek **both ways**. `--strict` also requires it with `<head>`/`<noscript>` removed, and with a naive regex strip that doesn't decode `&nbsp;`.
- **Page you'd actually get.** Requests are sent without `Accept-Language`, so the crawler sees the same page a plain request gets.
- **Wrong encodings handled.** Greek sites that declare the wrong character encoding (windows-1253/ISO-8859-7 sent as ISO-8859-1) are still read correctly.

How it follows the rules:
- **At most 1 request per second per domain.** This covers every request: robots.txt, tdmrep.json, each redirect hop and every page. It's slower if robots.txt sets a `Crawl-delay`. The offline test measures this.
- **robots.txt is respected** (RFC 9309), as are TDM-reservation and `noindex`/`noai` opt-outs.
- **Domains as the assignment defines them:** tldextract's default, without private suffixes, so `x.blogspot.com` → `blogspot.com`.

## Install

```bash
pip install -r requirements.txt
python test_local.py          # should end with ALL CHECKS PASSED (about 1 minute)
```

## The plan for two people, until Monday night

The bottleneck is **finding candidate domains**, not checking them. One laptop checks tens of thousands of domains per hour (measure yours with the test run). So start from the biggest candidate lists available, and let link-following find Greek sites on `.com`, `.eu` and other endings.

**Setup (Saturday, ~1 hour, both)**
1. Create the GitHub repo and push this code. Both clone it.
2. Make a **shared folder** that syncs on both laptops, e.g. a Google Drive, Dropbox or OneDrive folder called `greek-exchange`. The crawlers use it to hand each other domains.
3. Build the seed lists (they stream, ~10–40 min each). Split the work:
   - Person A: `python seed_sources.py cc-graph -o seeds_cc.txt` (~940 MB download, all `.gr` and `.cy` domains Common Crawl knows)
   - Person A, then: `python seed_sources.py wikidata -o seeds_wikidata.txt` (~30 s, official websites of Greek/Cypriot things)
   - Person B: `python seed_sources.py corpus fineweb2 -o seeds_fineweb2.txt` (reads only the URL column of FineWeb-2's Greek pages; ~6 min per file, 20 files, 8 in parallel). This is the main source of Greek sites on `.com`, `.eu`, `.net`…: one file alone gave 136k domains, a third of them not `.gr`/`.cy`.
   - Person B, then: `python seed_sources.py wiki -o seeds_wiki.txt` and `python seed_sources.py wiki --wiki elwiktionary -o seeds_wikt.txt`

   Then put all seed files into the shared folder, so both have them.
4. Test run on each laptop (5 minutes). Check the output looks sensible and note the rate printed in the "progress" lines:
   ```bash
   python crawler.py --db test.db crawl --seeds seeds.txt --max-domains 300 --print all
   ```

**Crawl (Saturday evening → Monday evening, both laptops)**

Person A:
```bash
python crawler.py --db greek_sites_A.db crawl --shard 0/2 --exchange-dir "PATH/TO/greek-exchange" \
  --seeds seeds.txt --seeds seeds_cc.txt --seeds seeds_fineweb2.txt --seeds seeds_wiki.txt \
  --seeds seeds_wikt.txt --seeds seeds_wikidata.txt \
  --workers 150 --print greek --user-agent "GreekSiteFinder/1.0 (+mailto:YOUR_EMAIL)"
```
Person B: the same, but with `--db greek_sites_B.db` and `--shard 1/2`.

- The two laptops split the domains by hash, so no domain is checked twice. When one finds a domain that belongs to the other, it drops it in the shared folder (every 10 minutes) and the other picks it up.
- **Stopping and restarting is safe.** Ctrl-C finishes the sites in progress. Run the same command again to continue; the seed files can stay in the command.
- **Keep the laptops awake and plugged in**, and use a wired connection if you can.
  - Windows: Settings → Power → Sleep: Never.
  - macOS: run `caffeinate -i` in a second terminal.
  - Linux: `systemd-inhibit python crawler.py ...`
- **DNS:** at 30+ sites per second, a home router's DNS can struggle. If you see many `down` results with "NameResolutionError", set the laptop's DNS to 1.1.1.1 or 8.8.8.8.
- **Check progress** any time: `python crawler.py --db greek_sites_A.db stats`. You can also open `visited_sites.csv`.
- **Tuning:**
  - If the CPU stays low and the rate is limited, raise `--workers` (200–300).
  - If the queue runs low, raise `--discover-pages 6` to follow more links per Greek site.
  - `--no-tdmrep` saves one request per site.

**Monday afternoon:** retry the domains that were down (temporary failures), once, on each laptop:
```bash
python crawler.py --db greek_sites_A.db retry
```
Then run the crawl command again for a few hours.

**Monday night: finish**
1. Stop both crawlers. Copy `greek_sites_B.db` to Person A's laptop, next to `greek_sites_A.db`.
2. Open `notebook.ipynb` and set the e-mail, then **Run All**:
   - It merges both databases into `domains.txt` (**N**).
   - It draws the sample with the seed (`SEED`, n = 500).
   - It saves the texts the crawler saw (`sample/texts/`), re-checks every sampled homepage live (~10–20 min) and prints **N, n, k, P, Score**.
   - It draws the 4 report figures into `figures/`.
3. Commit to GitHub: the code, `domains.txt`, `sample/` and `figures/`. The databases and `visited_sites.csv` are too big; `.gitignore` skips them.

**Tuesday:** write the report (max 3 pages: 3–4 figures with captions, then approach and story). The deadline is 08/12 23:55.

## Notes for the report
- **Where you searched:**
  - domains of the Greek-language pages in FineWeb-2 (a Common Crawl corpus, 2013–2024), which brought Greek sites on any ending;
  - official websites of Greek/Cypriot entities on Wikidata;
  - Common Crawl's domain-level web graph (Aug–Oct 2026 release, 135M domains), filtered to `.gr` and `.cy`;
  - external links of Greek Wikipedia and Wiktionary;
  - links found on Greek homepages and a few inner pages per Greek site.
- **Filtering:**
  - the Section 1 rule on the homepage;
  - blank pages excluded;
  - accepted only if Greek under both tag-removal methods;
  - large platforms (Facebook, Google…) skipped.
- **Statuses in the database:** `greek`, `not_greek`, `blank`, `down` (unreachable or HTTP error), `blocked` (robots.txt), `opted_out` (TDM/noindex). `python crawler.py export all.csv` writes every checked domain with its share.
