# Alectra Green Button: downloader and usage analytics

Downloads your hourly electricity data from Alectra Utilities in Green Button
format, keeps it in a database (SQLite or MySQL, your choice), and analyses it: daily and monthly
trends, time-of-day patterns, always-on load, unusual days, and **which Ontario
price plan (Time-of-Use, Ultra-Low Overnight or Tiered) is cheapest for you**.

It is also a small **multi-user web app**: friends sign up with an invite code,
upload their own Green Button XML files and get their own private dashboard.

## Setup

```bash
cd /opt/green_button
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium   # add --with-deps on a fresh machine
./gb setup                                        # choose SQLite or MySQL, create tables and your admin account
./gb db migrate-sqlite                            # only if you have an old data/usage.db to bring over
```

`gb setup` asks where to keep accounts and usage data:

| | SQLite | MySQL / MariaDB |
|---|---|---|
| Install | Nothing: one file, `data/home-energy.db` by default | An existing server; create the database and a user first |
| Good for | You and a handful of friends | Many users, or if you already run MySQL |
| Backups | Copy the file (`sqlite3 data/home-energy.db ".backup backup.db"` while running) | `mysqldump` |

It writes the choice to `config.toml` (readable only by you), creates the tables,
the sign-up invite code and the encryption key for saved Alectra details, and your
administrator account. To set things up by hand instead, copy
`config.example.toml` to `config.toml`, set `[database]` (`backend = "sqlite"` with
`path`, or `backend = "mysql"` plus the `[mysql]` table), then run `./gb db init` and
`./gb users add YOURNAME --admin`. A config with `[mysql]` but no `[database]` uses
MySQL; `GB_MYSQL_PASSWORD` overrides the MySQL password.

The tables are `users`, `sessions`, `readings` (per user, hourly), `imports`,
`reports` (each user's cached dashboard), `alectra_links` (automatic downloads) and
`settings` (invite code). CLI data commands (`download`, `import`, `analyze`,
`report`, `export`, `status`) work on **your** account: the only admin, or
`owner = "NAME"` under `[web]`, or `--user NAME`.

## Quick start

Save the details from your Alectra bill (account name, account number, phone) for your
account, either on the web app's **Upload** page under *Automatic download from Alectra*
or on the command line:

```bash
./gb users set-alectra YOURNAME   # prompts for the three details; stored encrypted in the database
```

Then:

```bash
./gb inspect               # optional first check: signs in and lists what the download page offers
./gb download --report     # fetch data, import it, rebuild the dashboard
./gb analyze               # summary in the terminal
```

This uses Alectra's **Green Button portal**
([alectrautilitiesgbportal.savagedata.com](https://alectrautilitiesgbportal.savagedata.com/)),
which identifies you by account name, account number and phone number. There's no
password or CAPTCHA, so scheduled downloads just work. These three details act as your
key to your usage data, so they're stored encrypted in the database (the key is
`data/secret.key`, readable only by you) and never in `config.toml`. Configs from older
versions that still have them under `[gbportal]` are moved with `./gb db move-alectra`
(this also deletes them from the file); downloads also move them automatically.

### Signing in to My Alectra (only for `method = "portal"`)

The older method goes through the main My Alectra site with your username and
password. You only need it if the Green Button portal doesn't work for you.

`gb login` saves the session in `data/browser-profile/`; later downloads reuse it.
Pick the mode that suits how you reach the server:

| Mode | When to use |
|---|---|
| `gb login --terminal` (default with no display, e.g. over SSH) | Type your username, password and any verification code in the terminal. A headless browser fills in the My Alectra form for you. |
| `gb login --remote` | Use this if terminal sign-in fails, for example because My Alectra's reCAPTCHA blocks it. A headless browser on the server is controlled from Chrome on your own computer through an SSH tunnel. You see the real page and sign in yourself. |
| `gb login --window` (default with a display) | A normal browser window, if the server has a desktop. |

`--remote` step by step (the command prints these with the right port and address):

1. On the server: `./gb login --remote`
2. On your computer: `ssh -N -L 9222:127.0.0.1:9222 you@server`
3. In Chrome on your computer, open `chrome://inspect/#devices`, click **Configure…**, add `localhost:9222`, then click **Done**
4. Under **Remote Target**, click **inspect** next to "My Alectra". A live, clickable view of the page opens. Sign in and tick **Remember Me**
5. Back on the server, press Enter

The debugging port listens on `127.0.0.1` only, so it's reachable just through your SSH tunnel.

**Automatic re-login.** If the saved session expires, an unattended `gb download`
signs in again by itself when `ALECTRA_USERNAME` and `ALECTRA_PASSWORD` are set,
for example in an `EnvironmentFile` for the systemd service (`chmod 600`). If
My Alectra asks for a verification code or shows a CAPTCHA, it stops and asks you
to run `gb login` again. A failed sign-in saves a screenshot to `data/debug/`.

To try everything without an account, use synthetic data in a separate folder:

```bash
./gb --data-dir demo sample
./gb --data-dir demo import demo/sample
./gb --data-dir demo report     # -> demo/report.html
```

## Web app and accounts (nginx)

The dashboard is served by `gb serve` (Flask on waitress, `127.0.0.1:8740`), with
nginx forwarding `/energy/` to it. Install both once (needs sudo):

```bash
sudo ./deploy/install-nginx.sh --domain example.com   # your HTTPS domain; leave out for LAN only
```

This creates the database tables, installs and starts `greenbutton-web.service`
(allowed to write to the SQLite folder when you use SQLite),
installs `deploy/nginx-greenbutton.conf` as `/etc/nginx/snippets/greenbutton.conf`
(included in the LAN default server and your domain's Certbot-managed HTTPS server, with a
backup and automatic rollback if `nginx -t` fails), and removes the old nginx
basic-auth file: the app's own logins replace it. Then open:

- https://example.com/energy/
- http://SERVER-LAN-IP/energy/ (LAN; plain HTTP, so passwords cross your LAN unencrypted)

**Inviting friends:** send them the link and the invite code (`./gb invite`). They
choose a username and password, then upload XML files on the **Upload** page; the
page explains how to get them from Alectra's Green Button portal. Each person sees
only their own data. Uploads are merged, so overlapping files are fine.

**Admin page:** administrators get an **Admin** tab in the web app. It lists everyone
who signed up (data, bills, last login, automatic-download status) and lets you show,
change or close the invite code, reset passwords, rename, change the price plan,
make or remove admins, block or unblock, set up or remove Alectra details, and delete
data or accounts. A blocked account is logged out, can't log in and isn't downloaded
for; its data is kept. You can't block, demote or delete yourself there. The same
tasks are available on the command line:

| Task | Command |
|---|---|
| Show / change / close the invite code | `gb invite`, `gb invite --new`, `gb invite --set CODE`, `gb invite --off` |
| List accounts | `gb users list` |
| Forgotten password | `gb users reset-password NAME` prints a temporary password; they must pick a new one at login, and their other sessions end |
| Add an account yourself | `gb users add NAME [--admin]` |
| Remove an account and its data | `gb users delete NAME` |
| Admin rights | `gb users make-admin NAME`, `gb users remove-admin NAME` |
| Block / unblock an account | `gb users block NAME`, `gb users unblock NAME` |
| Logs | `journalctl -u greenbutton-web -f` |
| After updating the code | `sudo systemctl restart greenbutton-web` |

Users can change their password, set their price plan, delete their data or
delete their account on the **Account** page.

**Automatic download from Alectra** (until this site is registered for Green Button
Connect): on the **Upload** page a person can enter the account name, account number
and phone number from their Alectra bill and tick a consent box. The site then signs
in to Alectra's Green Button portal for them every morning, and on demand with
**Download now**. They can pause, change or remove it at any time. You can set it up
for someone with `gb users set-alectra NAME` (they see "set up by the site
administrator") and remove it with `gb users clear-alectra NAME`; `gb users list` shows
each account's status, and `gb --user NAME download` runs one account now.

- The details are encrypted (Fernet) in the `alectra_links` table with the key in
  `data/secret.key`, created by `gb db init`. **Back up that file**: without it the
  saved details can't be read and people have to enter them again.
- Other people's downloaded files are deleted once imported (the readings are in the
  database). If a download fails, a screenshot is kept in `data/debug/u<id>/`; it shows
  their account details, so delete it once you've looked.
- After 5 failed daily runs in a row (e.g. wrong details), automatic download pauses
  itself and the Upload page asks the person to check their details.

**Security:** passwords need at least 8 characters, including a number and a symbol, and are hashed with scrypt; session cookies are random,
HttpOnly, SameSite=Lax and Secure over HTTPS, and only their SHA-256 is stored.
Sessions last 30 days from last use. Logins are rate-limited (8 failures per IP
and username per 15 minutes) and so are sign-ups (5 per IP per hour). State-changing
requests need a custom header and a same-site Origin (CSRF protection). Uploads
must be XML (no DOCTYPE), 25 MB per file and 30 files per batch. You, as the server
admin, can read everyone's data in the database; the Account page tells users that.

`gb report` still writes `data/report.html`, a single-file snapshot of your own
dashboard that opens from disk.

The dashboard has these pages:

| Page | What it answers |
|---|---|
| **Overview** | **Projection for the month in progress** (usage and cost on each plan, with a likely range, against last month and the same month last year), usage trends, monthly TOU breakdown, average day, heatmap, unusual days |
| **Seasons** | Typical usage for winter (Dec–Feb), spring, summer and fall; each season compared with its typical level and with the year before; the typical day per season. **Compare a period with its season**: the last 7 or 30 days, this or last month, the season so far, or any past season, against the typical for the season or the same season last year, with the cost difference and where in the day it comes from |
| **Plan what-if** | "If I were on a different plan, how would my bill change?" Pick your current plan; see each alternative's total, monthly cost and the difference, for the last 3/6/12/24 months or all data |
| **Shift what-if** | "If I moved usage from these hours to those, what would I save?" Presets (evening → overnight, EV charging, daytime → after 7 pm, morning peak → midday) or drag across a 24-hour grid that shows TOU/ULO prices; set a % or kWh/day; weekdays or every day. Shows savings per plan, the before/after average day, and savings by month |
| **Data** | Coverage, the price schedules in use, CSV downloads |
| **Upload** | Automatic download from Alectra (set up, Download now, pause, remove); drop Green Button XML files; upload history |
| **Account** (your name, top right) | Price plan, change password, delete data or account, log out |

The Seasons and what-if pages can show the **electricity charge** alone, or the
**estimated bill impact**: the change plus 13% HST, less the Ontario Electricity
Rebate in effect at the time. Delivery and regulatory charges are the same on every
plan, so they don't affect the difference. Each account's current plan is saved on
the server (Account page, or the Plan what-if page).

## How the download works

Alectra offers Green Button data three ways ([alectrautilities.com/green-button](https://alectrautilities.com/green-button)):

| `method` | Sign-in | Notes |
|---|---|---|
| `gbportal` (default) | Account name, account number and phone number from your bill | [Green Button portal](https://alectrautilitiesgbportal.savagedata.com/). A headless browser fills in the form, picks XML and the date range, and saves the file. Signs in fresh on every run, so no session to expire |
| `portal` | My Alectra username and password (`gb login`) | My Alectra → Usage Data → Green Button Download My Data. The site uses reCAPTCHA |
| `connect` | OAuth (`gb connect-auth`) | Connect My Data API; only for registered third parties |

Each download fetches from the last stored reading (with 3 days of overlap) up to
today; the first run asks for about 26 months. Overlapping readings are merged, never
duplicated.

**How the Green Button portal behaves** (worked out against the live site on 2026-12-05):

- After sign-in: **Download My Data** opens a form with From/To dates, three checkboxes
  and a download icon per account. The tool ticks only *Electricity Usage Data*.
- The form accepts dates from **two years back** (today minus 2 years plus 1 day) up to today.
  Earlier start dates are moved up automatically.
- The "To" date is **excluded** and days are UTC days, so long ranges are fetched in
  ~3-month pieces (`chunk_days`) that meet end-to-start, with nothing lost between them.
- The XML holds three series: hourly **delivered** kWh, hourly **net** kWh (stored
  separately; the same as delivered without solar), and daily **meter register** reads,
  which are cumulative and aren't stored as usage.
- **Daylight-saving bug in the source data:** the hourly readings are stamped with a fixed
  EST offset all year, so in summer each one is an hour late. The parser checks the hourly
  data against the register reads in the same file and corrects it when that's what fits
  (`parse_espi_xml(..., dst_fix="auto")`). After the fix, 724 of 728 days match the meter
  register exactly. The exceptions are the DST changeover days: the provider sends 24
  readings for the 25-hour fall-back day, so 1 hour a year is missing.

**If a download fails:** run `./gb inspect`. It signs in, opens Download My Data, and
saves a screenshot plus a list of the page's controls to `data/debug/`. Adjust
`[[gbportal.steps]]` in `config.toml` to match. Failed runs also save a screenshot.

**Manual files work too.** Anything you download by hand (XML, CSV or ZIP) can be loaded:

```bash
./gb import ~/Downloads/Alectra_Electric_*.xml
./gb import ~/Downloads/greenbutton/        # a whole folder
```

## Run it automatically

`sudo ./deploy/install-nginx.sh` installs two system timers (running as you):

- `greenbutton.timer`, daily at about 7:30: `gb download --all` downloads for every
  account with automatic download on (yours included), using the details saved in
  the database.
- `greenbutton-queue.timer`, every 10 minutes: `gb download --queued` runs the
  "Download now" requests from the web app.

Each download starts a few days before that account's latest reading (or about 2
years back the first time) and merges into its history. Accounts are fetched one
after another with a short pause, and a lock stops two runs from overlapping. Check
them with `systemctl list-timers 'greenbutton*'` and `journalctl -u greenbutton -u greenbutton-queue`.

Alectra's interval data usually lags by a day or two, so a daily run is plenty.

## Commands

| Command | What it does |
|---|---|
| `gb inspect` | Sign in to the Green Button portal and list what the page offers (no download) |
| `gb login [--terminal \| --remote \| --window]` | My Alectra method only: sign in once; saves the session |
| `gb download [--start D --end D] [--report] [--show-browser] [--method gbportal\|portal\|connect]` | Fetch new data for your account and import it (`--user NAME`: an account with saved Alectra details) |
| `gb download --all` / `--queued` | Every account with automatic download on (daily) / only "Download now" requests |
| `gb connect-auth` | Authorise Green Button Connect My Data |
| `gb import FILES...` | Import Green Button XML/CSV/ZIP files or folders |
| `gb analyze [--start D --end D] [--json]` | Terminal summary, or JSON for other tools |
| `gb report [--start D --end D] [--out FILE]` | Rebuild your cached dashboard and the standalone `data/report.html` |
| `gb export [--out FILE]` | All readings as CSV (local time) |
| `gb status` | What's in the database |
| `gb setup [--backend sqlite\|mysql]` | First-time setup: database choice, tables, admin account |
| `gb db init` / `gb db migrate-sqlite [--sqlite FILE]` | Create the tables / copy an old single-user `usage.db` into your account |
| `gb db move-alectra` | Move Alectra details left under `[gbportal]` in `config.toml` by older versions into your account in the database, and delete them from the file |
| `gb users list\|add\|reset-password\|delete\|make-admin\|remove-admin [NAME]` | Manage accounts |
| `gb users set-alectra NAME` / `clear-alectra NAME` | Save (prompts, stored encrypted) / remove someone's Alectra details for automatic download |
| `gb invite [--new \| --set CODE \| --off]` | Sign-up invite code |
| `gb serve [--host H --port P]` | Run the web app (normally via `greenbutton-web.service`) |
| `gb sample` | Generate synthetic data for testing |

Global options: `--config FILE`, `--data-dir DIR`, `--user NAME`.

## What the analysis includes

- **Month-end projection**: the month in progress is forecast day by day from your last three weeks (weekdays and weekends/holidays apart, with their hourly shape), adjusted for how your usage changed over the same weeks a year earlier, and priced hour by hour on all three plans. The likely range comes from backtesting the same method on every past complete month from the same day of the month (10th–90th percentile of the outcomes); `gb analyze` prints the projection too.
- **Totals and trends**: kWh per day and month, 7-day average, the last 30 days compared with the 30 days before and with the same period a year earlier.
- **Price-plan comparison**: each hour is priced under TOU, ULO and Tiered using the OEB prices in effect on that date, including weekend and holiday rules and the summer/winter tier thresholds. It also shows how much evening use you would need to move overnight for ULO to pay off.
- **Time-of-use breakdown**: kWh in off-, mid- and on-peak periods by month.
- **Seasons**: per-season kWh/day, cost and on-peak share; changes against the typical season and the same season a year earlier; recent usage against what's normal for the season. Each day is compared with days of the same season and the same type (weekday or weekend/holiday), leaving out the days being compared.
- **Load shape**: the average weekday and weekend day hour by hour, averages by day of week, and an hour-by-hour heatmap of every day.
- **Always-on load**: the median of each day's lowest hour, i.e. your 24/7 baseline, and its share of total use.
- **Peak demand and unusual days**: days above 1.5× the median of the surrounding four weeks, and the top-10 days.

**About the costs:** only the electricity (commodity) line is modelled, since
that's the part that differs between plans. Delivery, regulatory charges, HST
and the Ontario Electricity Rebate apply the same way on every plan, so the
comparison still holds, but the dollar figures aren't your full bill. Tiered
thresholds use calendar months pro-rated for partial months, not your exact
billing cycle.

**Prices** are built in for Nov 2024, Nov 2025 and Nov 2026, each with its Ontario Electricity Rebate (13.1%, 23.5% and 15.7%). The Nov 2026
figures were taken from Hydro One's published rate graphics and should be
checked against [oeb.ca](https://www.oeb.ca/choice-and-protection/electricity-rates).
When the OEB announces new prices (usually for Nov 1), add a `[[prices]]` block
to `config.toml`.

## Layout

```
greenbutton/
  parser.py     ESPI XML and CSV parsing -> readings (UTC, kWh)
  db.py         Database connection and schema for SQLite and MySQL (`gb db init`)
  store.py      Per-user readings and import history (upsert); reads the old single-user file
  auth.py       Accounts (scrypt), sessions, invite code
  dashboards.py Builds and caches each user's dashboard in the database
  autodownload.py  Automatic downloads per account (encrypted Alectra details, daily + queue runs)
  server.py     The web app: pages, login/sign-up, uploads, per-user data (`gb serve`)
  download.py   Portal automation (Playwright) and Connect My Data OAuth client
  rates.py      Ontario RPP prices, TOU/ULO periods, OEB holidays, tier thresholds
  analytics.py  All the analysis; returns a JSON-serialisable dict
  webdata.py    Builds the dashboard payload (hourly data + period codes per day)
  webapp/       The web app: index.html, app.css, app.js (no external dependencies)
  report.py     Writes the single-file standalone report
  cli.py        The `gb` command
deploy/         greenbutton-web.service, daily and queue download timers, nginx snippet, install-nginx.sh
data/           downloads, browser session, standalone report (private)
```

`data/` contains your session cookies and usage history. Keep it private (`chmod 700 data`).

## License

MIT. See [LICENSE](LICENSE).
