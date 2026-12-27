# BIS Working Papers Monitor

An independent, self-hosted monitor for [BIS Working Papers](https://www.bis.org/publications/working-paper). It indexes new papers, ranks them with configurable rules, sends optional email digests, and keeps a Markdown archive and searchable web dashboard. This project is not affiliated with or endorsed by the BIS.

## Try it on your computer

Requires Python 3.11 or later. For example, with [uv](https://docs.astral.sh/uv/):

```sh
uv venv --python 3.12
uv pip install -r requirements-dev.txt
cp .env.example .env
./run_local.sh
```

Open <http://127.0.0.1:8099>. The site is empty until the first check, which stores the papers that exist today and mails nothing. It reads about 140 listing pages from BIS and takes a few minutes. `run_local.sh` does not start it by itself. Set `ADMIN_TOKEN` in `.env`, restart the app, and start the check on the page `/admin`, or with this, where the token is the same as in `.env`:

```sh
export ADMIN_TOKEN=...
curl -X POST -H "X-Admin-Token: $ADMIN_TOKEN" 'http://127.0.0.1:8099/admin/run?send_email=false'
```

The app reads `.env` only when it starts. Without `ADMIN_TOKEN`, the admin functions are off.

## Deploy step by step

The app needs a place that is always on and keeps its files, because the database remembers which papers were already sent. Use A if your server may send email, and B if you prefer a hosting service.

### A. On your own Linux server

The app runs its own weekly timer and sends the mail itself. If a check or a mail fails, it tries again after 1, 3 and 8 hours. Some hosting companies block outgoing SMTP; step 5 tells you whether yours does.

1. Give the app a user of its own, and open a shell as that user. `python3 --version` must say 3.11 or later. On Debian and Ubuntu:

   ```sh
   sudo apt install git python3-venv sqlite3
   sudo useradd --system --create-home --home-dir /opt/bis-monitor bis
   sudo -Hu bis bash
   ```

   In the new shell, install the app:

   ```sh
   cd /opt/bis-monitor
   git clone https://github.com/flukier1016/bis-wpapers-monitor-open-source.git app
   python3 -m venv app/.venv
   app/.venv/bin/pip install -r app/requirements.txt
   mkdir data
   install -m 600 app/.env.example app/.env
   ```

2. In the same shell, fill in the settings with `nano app/.env`, then leave the shell with `exit`:

   | Variable | Value |
   |---|---|
   | `DATA_DIR` | `/opt/bis-monitor/data` |
   | `TIMEZONE`, `CRON_DAY_OF_WEEK`, `CRON_HOUR` | When to check, for example `Europe/Berlin`, `mon` and `9` |
   | `ADMIN_TOKEN` | A long random value: `openssl rand -hex 32` |
   | `PUBLIC_URL` | The address of the site, for the links in the mail |
   | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | Your mail account. Gmail needs an [app password](https://support.google.com/accounts/answer/185833) |
   | `MAIL_TO` | The recipients, separated by commas. They see each other's addresses |

3. Create `/etc/systemd/system/bis-monitor.service`:

   ```ini
   [Unit]
   Description=BIS Working Papers Monitor
   Wants=network-online.target
   After=network-online.target

   [Service]
   User=bis
   WorkingDirectory=/opt/bis-monitor/app
   ExecStart=/opt/bis-monitor/app/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8099
   Restart=on-failure

   [Install]
   WantedBy=multi-user.target
   ```

4. Start it and follow the first check in the log. It ends with “Baseline complete”.

   ```sh
   sudo systemctl enable --now bis-monitor
   sudo journalctl -u bis-monitor -f
   ```

5. Test the mail login, with the token from `.env`. This sends nothing; `/admin/test-email` sends a test message to everyone in `MAIL_TO`.

   ```sh
   curl -X POST -H "X-Admin-Token: YOUR_TOKEN" http://127.0.0.1:8099/admin/check-smtp
   ```

6. To open the site to others, put a web server with HTTPS in front of it. With [Caddy](https://caddyserver.com/), this is the whole configuration. It gets the certificate by itself, once the domain points to your server and ports 80 and 443 are open:

   ```
   papers.example.com {
       reverse_proxy 127.0.0.1:8099
   }
   ```

The other commands on this page start in the folder of the app. To get there later, enter `sudo -Hu bis bash` and `cd /opt/bis-monitor/app`. The data directory is `../data`.

### B. On Railway, with GitHub Actions sending the mail

[Railway](https://railway.com/) allows outgoing SMTP only on its Pro plan and above. On the other plans, let the included workflow send the mail: it asks the service for the digest once a week, mails it and reports back. (On Pro you can instead set the SMTP variables of way A on the service, leave out `EXTERNAL_MAILER`, and stop after step 5.)

1. Make your own copy of this repository. On GitHub, choose **+**, then **Import repository**, and make it private: in a public repository anyone can read the workflow logs, and GitHub stops scheduled workflows after 60 days without activity.
2. In Railway, create a project from that repository.
3. In the settings of the service, enter the start command and the health check path, and generate a domain. (Railway reads `railway.json` only for older services, and only until 2027-01-01.)

   ```
   uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips '*'
   ```

   ```
   /healthz
   ```

4. Attach a volume to the service with the mount path `/data`, and turn on weekly backups for it.
5. Set the variables of the service and deploy. The first check starts by itself; the log ends it with “Baseline complete”.

   ```
   DATA_DIR=/data
   ADMIN_TOKEN=<a long random value: openssl rand -hex 32>
   PUBLIC_URL=https://<the domain from step 3>
   MAIL_TO=you@example.com
   TIMEZONE=Europe/Berlin
   EXTERNAL_MAILER=true
   GITHUB_REPO=<your account>/<your copy>
   ```

6. In your copy on GitHub, open **Settings → Secrets and variables → Actions** and add:

   | Kind | Name | Value |
   |---|---|---|
   | Variable | `BIS_MONITOR_URL` | The same as `PUBLIC_URL` |
   | Secret | `BIS_ADMIN_TOKEN` | The same as `ADMIN_TOKEN` |
   | Secret | `SMTP_USER`, `SMTP_PASSWORD` | Your mail account. Gmail needs an [app password](https://support.google.com/accounts/answer/185833) |
   | Variable | `SMTP_HOST`, `SMTP_PORT`, `MAIL_FROM` | Only for a provider other than Gmail. Use port 465 if it has one; `MAIL_FROM` is a plain address |

7. Open **Actions → Weekly digest → Run workflow**. `dry-run` runs a check without mail; `preview` mails the three newest papers as a sample.

The digest is planned for Mondays at 01:07 UTC. To change that, edit `cron` in [`weekly-digest.yml`](.github/workflows/weekly-digest.yml). GitHub often starts scheduled runs late: in November and December 2026, those of this repository began 6 to 14 hours after the planned time. Nothing is lost by that, but if the hour matters, choose way A. If something is missing or fails, the run says what to fix. Read that before you run it again: when only the last call failed, the mail is already out.

### Keep it running

- **Monitoring.** Point an uptime monitor at `/healthz?strict=1`. It answers 503 when no check has succeeded for `STALE_AFTER_DAYS` days, when the latest digest was not delivered, or when it may not have reached everybody because the mail server refused a recipient or did not confirm. The last two end with the next digest that reaches everybody, or with a test mail from `/admin` that does. Plain `/healthz` only tells whether the process is running.
- **Backups.** The database is the only record of what was already sent. If it is lost, the next start stores a new baseline, and papers that came out in between are never mailed. On your own server, this writes a copy that you can store elsewhere:

  ```sh
  sudo -u bis sqlite3 /opt/bis-monitor/data/bis.db ".backup /opt/bis-monitor/bis-backup.db"
  ```

- **Updates.** The database is upgraded at the next start. Papers that an earlier version stored less completely are read again over the next checks, `RETRY_REPORTED` of them each time. On your own server:

  ```sh
  sudo -Hu bis bash -c 'cd /opt/bis-monitor/app && git pull && .venv/bin/pip install -r requirements.txt'
  sudo systemctl restart bis-monitor
  ```

  For way B, run this in a clone of your copy. Railway then deploys the new version by itself:

  ```sh
  git pull --no-rebase https://github.com/flukier1016/bis-wpapers-monitor-open-source.git main
  git push
  ```

- **One process.** Run the app once per data folder, without `--workers`. Two copies would check at the same time and send the digest twice, so a second one waits for 30 seconds and then refuses to start. On Windows and on network drives without file locks, nothing stops it.
- **PDF links of an old database.** BIS moved its files in August 2026. If you ran the monitor before that, repeat `curl -X POST -H "X-Admin-Token: YOUR_TOKEN" YOUR_SITE/admin/refresh-pdf-links` until it answers `"refreshed": 0`.
- **Older papers.** The first check reads the pages of the newest 60 papers (`BACKFILL_RECENT`). The others have a title, authors and a date, but no abstract, JEL codes, topics or priority, so those filters leave them out. To read 100 more, newest first, which takes a few minutes: `curl -X POST -H "X-Admin-Token: YOUR_TOKEN" "YOUR_SITE/admin/backfill?limit=100"`.
- **Secrets.** Use HTTPS for remote access, and send the admin token as a header, never in an address, because addresses end up in logs. Do not commit `.env`, the database or recipient lists.

## Settings

[`.env.example`](.env.example) lists every variable. Without `DATA_DIR`, the app uses `/data` if there is such a folder, and `./data` otherwise. A folder named in `DATA_DIR` must exist; if it does not, the app refuses to start, because a missing volume would otherwise go unnoticed.

These decide how a check behaves:

| Variable | Default | Meaning |
|---|---|---|
| `UI_LANG` | `en` | Language of the interface and the digest: `en` or `zh` |
| `CHECK_BUDGET_SECONDS` | `3600`, or `600` with `EXTERNAL_MAILER=true` | Time limit in seconds for one check; `0` means no limit. New papers whose page was not reached in time are mailed without an abstract, and the site gets it at the next check |
| `FETCH_RETRIES` | `3` | Extra attempts after a timeout, 429 or 5xx |
| `FETCH_MAX_WAIT_SECONDS` | `60` | Longest wait before another attempt. If BIS asks for a longer pause, the check stops sending requests |
| `RETRY_REPORTED` | `20` | How many older papers to complete after each check: those of the last two months that still lack a section, the PDF link or JEL codes, and those stored by an earlier version |
| `STALE_AFTER_DAYS` | `8` | Days without a successful check before the site warns |

### Change the ranking

The built-in rules favor fixed income, FX and monetary policy. The page `/ranking` lists the rules in use, and every paper page shows how its score adds up.

1. Copy [`app/ranking.toml`](app/ranking.toml) to `ranking.toml` in the data directory (`./data` unless `DATA_DIR` is set), or set `RANKING_FILE` to another path. The comments in the file explain each setting. Keep only what you change; anything left out keeps its built-in value. The two tables of weights are the exception: yours replace the built-in ones as a whole.
2. Edit it. For example, to follow labor markets instead:

   ```toml
   description = "labor markets"

   [jel.weights]
   J = 8
   E24 = 12

   [topics.weights]
   wage = 12
   employment = 10
   "*unemployment" = 12
   "crypto*" = -10        # a negative weight moves papers down
   ```

3. Compare with the ranking on the site. This changes nothing, and it names the topics that none of your papers mention:

   ```sh
   .venv/bin/python tools/ranking_preview.py data/ranking.toml
   ```

4. Restart the app. Stored papers are scored again once.

On Railway, the data directory is a volume that you cannot edit. Put the file into your copy of the repository instead, set `RANKING_FILE` to its name on the service, and look at the result on `/ranking`.

A file with a mistake is not used: the built-in rules stay in place, and `/ranking` and the log say what is wrong.

## Pages, feed and formats

| Address | What it gives |
|---|---|
| `/` | The papers, with search and filters |
| `/paper/1404` | One paper, with the parts of its score |
| `/feed.atom` | The newest papers for any RSS reader; `limit` up to 100 |
| `/api/papers.json` | The papers as JSON; `sort=relevance`, `limit` up to 500, `offset` |
| `/digest/latest.html`, `.txt`, `.md` | The latest digest as a web page, plain text or Markdown |
| `/ranking`, `/runs`, `/healthz` | The ranking rules, the history of checks, the state of the service |
| `/thesis` | Chinese-language research notes |

The home page, the feed and the JSON take the same filters:

| Parameter | Example | Finds |
|---|---|---|
| `q` | `dollar "term structure"` | Papers that contain every word, in any field or in the Chinese notes. `bank` also finds *banks* and *banking*, and a longer word whatever starts with it, such as `crypto` *cryptoassets*. Quotes find exactly these words, and `*` stands for any letters. `No 1404` finds that paper, and `Borio 2014` what Borio published in 2014 or wrote about that year |
| `jel` | `E5` | Papers with a code that starts like this, such as E52 or E58 |
| `year` | `2026` | Papers published in that year |
| `topic` | `Exchange rates` | Papers with that BIS topic |
| `tier` | `high` | `high`, `medium` or `low` priority |
| `view` | `scored` | Papers with an abstract; `zh` finds papers with Chinese notes |

To follow only some papers, subscribe to a filtered list, for example `/feed.atom?tier=high` or `/feed.atom?jel=E5`.

To see a digest without sending anything: the latest one as plain text, one of papers that you choose (useful before the first digest), and the complete email for a mail client.

```sh
.venv/bin/python tools/digest.py
.venv/bin/python tools/digest.py --papers 1404 1403
.venv/bin/python tools/digest.py --format eml > digest.eml
```

## How it works

The app walks the paginated BIS publications listing and queries paper pages, stores identifiers in SQLite, and compares each list with the existing baseline. Minimum-list-size checks help detect incomplete responses. Priorities combine JEL classifications, topics, abstract completeness and page count; see [Change the ranking](#change-the-ranking). Rankings express system rules, not the authors' views.

**Delivery.** When this service sends the mail, papers count as reported after the digest is handed to the mail server; if that fails, they are part of the next one. If a recipient was refused, or the server took the mail but did not confirm it, the papers still count as reported and the home page keeps saying so. When GitHub Actions sends the mail, papers stay unreported until that workflow confirms. Without a mail account, the archive and the website count as the delivery; with an incomplete one, such as a password but no `MAIL_TO`, new papers wait until it is complete. A check without email marks nothing as reported. If the process dies after the mail server asked for the body, nobody can tell whether it arrived, so exactly one delivery cannot be guaranteed.

The BIS website can change without notice, which may break retrieval. A full check currently requests about 140 listing pages, using a configurable delay. If the total changes on the way, the app reads the list once more; if the count still does not match, the check fails and nothing is stored. BIS also lists supplemental appendices without a working-paper number; those are counted for completeness but are not treated as separate papers. One paper with two addresses counts once. An entry with an obvious mistake, such as no number or the number of another paper, is left out and named in the run history, and the paper is reported once BIS corrects it; more than three such entries stop the check, because then the layout has probably changed.

When BIS corrects the number of a paper, its record, its archive file and the latest digest follow; the paper is recognized by its page address, title and authors, and is not mailed again. If more than ten known papers have another number at once, or more than three another title, the layout has probably changed: the check fails and stores nothing. If BIS really changed that many, set `MIN_LIST_RATIO=0` for one check.

Tests use saved page fixtures; they detect regressions against those snapshots but do **not** detect an upstream change by themselves. Review service logs and verify live behavior separately.

The optional `/thesis` collection contains existing **Chinese-language research notes**. Their review statuses describe the project's checks, not a guarantee of accuracy. Verify figures and attribution against the original paper before citing. Notes are unofficial, not BIS translations, and the BIS does not guarantee their accuracy or completeness. Each note links to its original source when the corresponding paper is available.

## Tests

```sh
.venv/bin/python -m pytest
```

No live email or production service is needed for the test suite.

The digests, the feed and the exported notes are compared word for word with the samples in `tests/golden/`. After an intended change, record them again and read the difference:

```bash
RECORD=1 .venv/bin/python -m pytest tests/test_golden.py
git diff tests/golden
```

## License and third-party material

Project code is available under the [MIT License](LICENSE). BIS source material, including saved BIS page fixtures and retrieved abstracts, remains subject to [BIS terms and conditions](https://www.bis.org/about/terms-conditions); the MIT license does not grant rights in third-party material. Users are responsible for ensuring their use, redistribution, and translations meet those terms. Research notes are analytical commentary and are not official BIS translations.
