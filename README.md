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
| `backup.py` | hourly safe copy of a crawler database while it runs |
| `CRAWL_GUIDE.md` | step-by-step instructions for the second laptop |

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

   Queue order: `.gr`/`.cy` first, then links found on Greek sites, then the rest. It is also **best-first**: every further Greek homepage that links to a domain still waiting moves it one step up the queue, so a site many Greek sites point to is checked early (never ahead of the `.gr`/`.cy` seeds). This is shared between the two laptops: a foreign domain that moves up is sent to its laptop again with the new priority.

How it protects accuracy (k/n multiplies the whole score):
- **Same rule as the organizer.** Acceptance uses exactly the Section 1 rule, applied to the homepage only.
- **Robust to how tags are removed.** "Remove all tags" can be coded in two common ways: joining the text pieces with spaces (`get_text(" ")`) or with nothing (`get_text()`, `text_content()`). Without spaces, adjacent words merge, so `<li>Αρχική</li><li>About</li>` becomes one mixed word. The crawler decides on the **spaced** share, which keeps such words apart, and records the joined share next to it. `--strict` requires ≥ 50% in all four variants: spaced, joined, with `<head>`/`<noscript>` removed, and with a naive regex strip that doesn't decode `&nbsp;`.
- **Page you'd actually get.** Requests are sent without `Accept-Language`, so the crawler sees the same page a plain request gets.
- **Refresh redirects followed.** A homepage that only sends the browser elsewhere on the same site with `<meta http-equiv="refresh" content="0;URL=...">` (e.g. `ened.gr` → `www.ened.gr`) is judged on the page a visitor ends up on. Only quick refreshes (≤ 5 s) within the same domain, at most 2 hops, with robots.txt checked for the new host.
- **Wrong encodings handled.** Greek sites that declare the wrong character encoding (windows-1253/ISO-8859-7 sent as ISO-8859-1) are still read correctly.

How it follows the rules:
- **At most 1 request per second per domain.** This covers every request: robots.txt, tdmrep.json, each redirect hop and every page. It's slower if robots.txt sets a `Crawl-delay`. The offline test measures this.
- **robots.txt is respected** (RFC 9309), as are TDM-reservation and `noindex`/`noai` opt-outs.
- **Domains as the assignment defines them:** tldextract's default, without private suffixes, so `x.blogspot.com` → `blogspot.com`.

## How the seed lists are built

The crawler can only check domains it knows about, so the number of Greek sites found depends mostly on where the candidate domains come from. `seed_sources.py` builds big candidate lists from public datasets. Each command writes a text file with one domain per line, which is given to the crawler with `--seeds`. The lists are kept in `src/`, which is in `.gitignore`: they are large and anyone can rebuild them with these commands.

| command | output | source | what it adds |
|---|---|---|---|
| `cc-graph` | `seeds_cc.txt` | Common Crawl web graph | almost every `.gr` / `.cy` domain |
| `corpus fineweb2` | `seeds_fineweb2.txt` | FineWeb-2, Greek part | Greek sites on **any** ending (`.com`, `.eu`, `.net`…) |
| `wiki` | `seeds_wiki.txt` | Greek Wikipedia | sites cited by Greek articles, any ending |
| `wiki --wiki elwiktionary` | `seeds_wikt.txt` | Greek Wiktionary | the same, smaller |
| `wikidata` | `seeds_wikidata.txt` | Wikidata | official websites of Greek/Cypriot organisations |

**`cc-graph`: every `.gr` and `.cy` domain.** Common Crawl publishes, with each web-graph release, a list of every domain it crawled or saw a link to: about 135 million lines, one per domain, written reversed (`gr.kathimerini` for `kathimerini.gr`). The script streams the ~1 GB gzip file without saving it, keeps the lines that start with `gr.` or `cy.`, and turns them back into normal domains. A quick byte search skips the other 99.8% of lines before any parsing, so the whole file takes about a minute and a half on a fast connection. Release: `cc-main-2026-aug-sep-oct` (`--release` picks another).

**`corpus fineweb2`: domains of Greek-language pages.** A TLD filter can't find Greek sites on `.com` or `.eu`. Web corpora built for training language models can: [FineWeb-2](https://huggingface.co/datasets/HuggingFaceFW/fineweb-2) runs language identification on Common Crawl pages (2013–2024) and publishes the Greek ones (`ell_Grek`, about 44 million pages) with their URL. The script reads **only the URL column** of its 21 Parquet files on Hugging Face, 8 files at a time, so it downloads a few GB instead of 78 GB. It reduces each URL to its domain and counts the Greek pages per domain; the file is sorted by that count, most first (`domain<TAB>count`). In a test, a single file gave 136,000 domains, a third of them not `.gr`/`.cy`. `corpus hplt` does the same with the HPLT 2.0 corpus.

**`wiki`: domains linked from Greek Wikipedia.** Wikimedia publishes the `externallinks` table of every wiki: one row per external link in any article. The script streams the dump of Greek Wikipedia (`elwiki`), or of another wiki with `--wiki` (`elwiktionary`, `elwikinews`…), pulls the URLs out of the SQL rows, and keeps their domains. Both dump layouts are handled: older dumps put thousands of rows on one long `INSERT` line and store plain URLs, while current dumps put one row per line and store the domain reversed (`https://gr.kathimerini.www.`). The script first read only lines starting with `INSERT` and found nothing in the current layout. Citations often point to an archived copy (`web.archive.org/web/2015/http://www.example.gr/...`, or `archive.ph/...`); the script takes the original site from inside such links, so `example.gr` is kept instead of `archive.org`. This added 302 domains (13%) to the Wiktionary list. Sorted by the number of links, most linked first.

**`wikidata`: official websites.** One SPARQL query to Wikidata asks for the official website (`P856`) of every item whose country (`P17`) or country of origin (`P495`) is Greece or Cyprus, whose citizenship (`P27`) is Greek or Cypriot, or whose language (`P407`) is Greek. About 88,700 items have country Greece or Cyprus, but only about 8% of them (mostly organisations, not villages or monuments) list a website, so this list is small. The file is sorted by the number of URLs per domain (`domain<TAB>count`).

**`list`: any other list.** Normalises any file of domains or URLs (plain, `.gz` or `.xz`, local or a URL), optionally keeping only some endings (`--tld gr cy`).

What all of them share:
- **Same domain rule as the crawler.** Every URL is reduced with the crawler's own `registered_domain()` (tldextract, without private suffixes), so `www.news.gr`, `blog.news.gr` and `https://news.gr/path` all become `news.gr`.
- **Seeds are only candidates.** Nothing in a seed list goes into the final list by itself. Each domain must pass the homepage check like any other.
- **Both laptops load all the seed files.** `--shard` decides which half of the domains each laptop checks.
- **`.gr` / `.cy` first.** The crawler checks seeds ending in `.gr` or `.cy` before the others, because they are much more likely to pass.

Measured on 05/12/2026:

| file | domains | time |
|---|---|---|
| `seeds_cc.txt` | 285,850 (275,295 `.gr`, 10,555 `.cy`) | 81 s |
| `seeds_fineweb2.txt` | 312,315 (132,557 not `.gr`/`.cy`; 173,902 not in `seeds_cc.txt`) | 25 min |
| `seeds_wiki.txt` | 206,368 (19,682 `.gr`/`.cy`; most are foreign sites cited as sources) | ~12 min |
| `seeds_wikt.txt` | 2,647 | ~2 min |
| `seeds_wikidata.txt` | 7,525 (3,997 also in `seeds_cc.txt`) | ~30 s |

## Install

```bash
pip install -r requirements.txt
python test_local.py          # should end with ALL CHECKS PASSED (about 1 minute)
```

## The plan for two people, until Monday night

The bottleneck is **finding candidate domains**, not checking them. One laptop checks tens of thousands of domains per hour (measure yours with the test run). So start from the biggest candidate lists available, and let link-following find Greek sites on `.com`, `.eu` and other endings.

**Setup (Saturday, ~1 hour, both)**
1. Create the GitHub repo and push this code. Both clone it.
2. Make a **shared folder** that syncs on both laptops. We use a Google Drive folder, `PDS-GreekWebCrawling`, kept "Available offline" with Drive in Stream mode, so only that folder is stored on disk. The crawlers use it to hand each other domains.
3. Build the seed lists on one laptop (see [How the seed lists are built](#how-the-seed-lists-are-built)), then put them in the shared folder so both have them:
   ```bash
   python seed_sources.py cc-graph -o src/seeds_cc.txt
   python seed_sources.py corpus fineweb2 -o src/seeds_fineweb2.txt
   python seed_sources.py wiki -o src/seeds_wiki.txt
   python seed_sources.py wiki --wiki elwiktionary -o src/seeds_wikt.txt
   python seed_sources.py wikidata -o src/seeds_wikidata.txt
   ```
4. Test run on each laptop (5 minutes). Check the output looks sensible and note the rate printed in the "progress" lines:
   ```bash
   python crawler.py --db test.db crawl --seeds seeds.txt --max-domains 300 --print all
   ```

**Crawl (Saturday evening → Monday evening, both laptops)**

Person A:
```bash
python crawler.py --db greek_sites_A.db crawl --shard 0/2 --exchange-dir "PATH/TO/PDS-GreekWebCrawling" \
  --seeds seeds.txt --seeds src/seeds_cc.txt --seeds src/seeds_fineweb2.txt --seeds src/seeds_wiki.txt \
  --seeds src/seeds_wikt.txt --seeds src/seeds_wikidata.txt \
  --workers 150 --print greek --user-agent "GreekSiteFinder/1.0 (+https://github.com/nikos-christodoulou/Greek-Web-Crawling)"
```
Person B: the same, but with `--db greek_sites_B.db` and `--shard 1/2`.

- The two laptops split the domains by hash, so no domain is checked twice. When one finds a domain that belongs to the other, it drops it in the shared folder (every 10 minutes) and the other picks it up.
- **Stopping and restarting is safe.** Ctrl-C finishes the sites in progress. Run the same command again to continue; the seed files can stay in the command.
- **Keep the laptops awake and plugged in**, and use a wired connection if you can.
  - Windows: Settings → Power → Sleep: Never.
  - macOS: put `caffeinate -i ` in front of the crawl command.
- **Hourly backup** of the database, in a second terminal: `python backup.py greek_sites_A.db` (safe while the crawler writes; keeps the last 6 copies in `backups/`).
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
2. Open `notebook.ipynb` and **Run All**:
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
