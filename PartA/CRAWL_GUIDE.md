# Crawl guide for the weekend (Person B)

We crawl on two laptops from tonight until Monday evening. Each laptop checks **its own half** of all domains, so no site is checked twice and the work splits evenly. Both laptops load **all** the seed files. The crawler decides which domains belong to which laptop, and when one laptop finds a link that belongs to the other, it passes it on through a shared folder.

You are **Person B**: database `greek_sites_B.db`, shard `1/2`.

---

## 1. Setup (tonight, about 30 min)

```bash
git clone https://github.com/nikos-christodoulou/Greek-Web-Crawling.git
cd Greek-Web-Crawling
python -m venv .venv
```

Activate the environment. You need to do this in **every new terminal** you open for the project:
- macOS / Linux: `source .venv/bin/activate`
- Windows: `.venv\Scripts\activate`

Then:
```bash
pip install -r requirements.txt
python test_local.py
```
The test takes about 1 minute and must end with **`ALL CHECKS PASSED`**. If it doesn't, send me the output.

**Shared folder (Google Drive):** I've shared a folder called `PDS-GreekWebCrawling` with you. The crawlers use it to pass domains to each other, so it has to sync to your laptop as a normal folder:
1. Install **Google Drive for desktop** (https://www.google.com/drive/download/) and sign in with the account I shared the folder with.
2. On drive.google.com → **Shared with me** → right-click `PDS-GreekWebCrawling` → **Organize → Add shortcut** → **My Drive**. Without this shortcut, the shared folder doesn't sync to your laptop.
3. Keep Drive's preferences on **Stream files** (the default; it does **not** download your whole Drive). Then, in Finder / File Explorer, right-click `PDS-GreekWebCrawling` → **Available offline**. Only this folder is then kept on your disk.
4. Find the local path:
   - macOS: `~/Library/CloudStorage/GoogleDrive-<your account>/My Drive/PDS-GreekWebCrawling`
   - Windows: `G:\My Drive\PDS-GreekWebCrawling` (the drive letter may differ)
5. Test it: put a file called `hello-from-B.txt` in the folder and tell me when it shows up on my side. I'll do the same.

This path is `EXCHANGE` below. It contains spaces, so always keep it in quotes.

> ⚠️ Keep the `.db` files **in the repo folder, not in the shared folder**. A sync program copying a database while it's being written can corrupt it. Only seed files and the crawler's exchange files go in the shared folder.

---

## 2. Get the seed lists (2 minutes)

I've already built all the seed lists and put them in the shared folder. Create a folder called `src` inside your repo folder (next to `crawler.py`), and copy these five files from `PDS-GreekWebCrawling` into it:

| File | What it is |
|---|---|
| `seeds_cc.txt` | every `.gr` / `.cy` domain Common Crawl knows |
| `seeds_fineweb2.txt` | domains of Greek-language pages (finds Greek sites on `.com`, `.eu`, `.net`…) |
| `seeds_wiki.txt` | domains linked from Greek Wikipedia |
| `seeds_wikt.txt` | domains linked from Greek Wiktionary |
| `seeds_wikidata.txt` | official websites of Greek/Cypriot organisations on Wikidata |

`seeds.txt` stays where it is, in the repo folder. We both load all six files. The `--shard` setting makes each laptop check only its own half of the domains.

---

## 3. Run the crawl (from tonight until Monday evening)

**Terminal 1, the crawler.** Use one long line, or the line breaks for your system: `\` on macOS/Linux, `^` in Windows cmd.

```bash
python crawler.py --db greek_sites_B.db crawl --shard 1/2 --exchange-dir "EXCHANGE" --seeds seeds.txt --seeds src/seeds_cc.txt --seeds src/seeds_fineweb2.txt --seeds src/seeds_wiki.txt --seeds src/seeds_wikt.txt --seeds src/seeds_wikidata.txt --workers 150 --print greek --user-agent "GreekSiteFinder/1.0 (+https://github.com/nikos-christodoulou/Greek-Web-Crawling)"
```

- `--user-agent` is sent with every request. It points to our GitHub repo, so a site owner who sees the crawler in their logs can find out what it is instead of blocking it. Use it exactly as written, so both laptops identify the same way.
- Leave out any `--seeds` file you don't have yet. When it arrives: **Ctrl-C, then run the same command again with the extra `--seeds`**. Nothing is lost, and domains already checked aren't checked again.
- On macOS, put `caffeinate -i ` in front of the command so the Mac doesn't sleep.

**Terminal 2, an hourly backup of the database:**
```bash
python backup.py greek_sites_B.db
```

**Keep the laptop plugged in, awake, and on a cable connection if you can.**
- Windows: Settings → System → Power → Sleep: **Never**.
- Also turn off automatic updates/restarts for the weekend if you can.

### If something goes wrong
- **Crash, power cut, restart, Ctrl-C:** just run the same command again. The crawler saves every site the moment it's checked, so you lose at most the sites that were being checked at that moment, and it continues where it stopped.
- **Database damaged:** the latest copy is in `backups/`. Copy it over `greek_sites_B.db` and run the command again.

---

## 4. Check on it (about twice a day)

```bash
python crawler.py --db greek_sites_B.db stats
```
This shows how many domains are `greek`, `not_greek`, `down`, `queued`, and so on. The crawler also prints a `progress:` line every minute with its rate per hour.

- **Rate is low and the CPU is mostly idle:** Ctrl-C and restart with `--workers 250`.
- **Lots of `down` with `NameResolutionError`:** your router's DNS can't keep up. Set the laptop's DNS to `1.1.1.1` and `8.8.8.8`, then restart the crawl.
- **`queued` close to 0:** restart with `--discover-pages 6`, so the crawler follows more links per Greek site.

Send me the `stats` output in the morning and evening so we can compare the two laptops.

---

## 5. Monday night - Tuesday

- **Retry (Tuesday morning):** Ctrl-C and wait until it exits, then re-queue the sites that failed for a reason a second try can fix (timeouts, refused connections, server errors). Expired domains and 403/404 responses are left alone:
  ```bash
  git pull
  python crawler.py --db greek_sites_B.db retry --transient
  ```
  Then start the same crawl command again. It re-checks those sites first, then continues with whatever is still queued. Stop it at the time we agree.
- **Around noon, at the time we agree:** Ctrl-C to stop, wait until it exits, then **send me `greek_sites_B.db`** (preferably zipped to save space, Google Drive/WeTransfer, since it may be several hundred MB). I merge both databases in the notebook, draw the sample and compute N, n, k, P and the score.


---

**Deadline: Tuesday 08/12, 23:55.** Tuesday is for the report.
