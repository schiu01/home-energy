"""Command-line interface: `python -m greenbutton <command>` (or the ./gb wrapper)."""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import getpass
import os

from . import analytics, auth, autodownload, dashboards, db, download, parser, report, sample, webdata
from .rates import RateBook
from .store import SQLiteStore, Store

ROOT = Path(__file__).resolve().parent.parent


def load_config(path: Path) -> dict:
    if path.exists():
        with path.open("rb") as f:
            return tomllib.load(f)
    return {}


class Ctx:
    def __init__(self, args):
        self.config_path = Path(args.config)
        self.cfg = load_config(self.config_path)
        data_dir = Path(args.data_dir or self.cfg.get("data_dir", ROOT / "data")).expanduser()
        if not data_dir.is_absolute():
            data_dir = ROOT / data_dir
        self.data_dir = data_dir
        self.downloads = data_dir / "downloads"
        self.profile = data_dir / "browser-profile"
        self.sqlite_path = data_dir / "usage.db"  # the original single-user database, read by `gb db migrate-sqlite`
        self.username = getattr(args, "user", None) or (self.cfg.get("web") or {}).get("owner")
        self._conn = None
        self.portal = self.cfg.get("portal", {})
        web_dir = Path(args.web_dir or self.cfg.get("web_dir", ROOT / "web")).expanduser()
        self.web_dir = web_dir if web_dir.is_absolute() else ROOT / web_dir
        self.rates = RateBook.from_config(self.cfg.get("prices"))

    def conn(self):
        if self._conn is None:
            self._conn = db.connect(self.cfg)
        return self._conn

    def user(self) -> auth.User:
        """The account CLI data commands work on: --user, else [web] owner, else the only admin."""
        u = auth.owner(self.conn(), self.username)
        if u is None:
            if self.username:
                sys.exit(f"No user named {self.username!r}. List them with `gb users list`.")
            sys.exit("Which account? Pass --user NAME (or set owner = \"NAME\" under [web] in config.toml). "
                     "Create your account first with `gb users add NAME --admin`.")
        return u

    def store(self) -> Store:
        return Store(self.conn(), self.user().id)


def _import(ctx: Ctx, paths, kind: str = "import") -> int:
    st = ctx.store()
    total = 0
    for p in parser.iter_files(paths):
        try:
            data = p.read_bytes()
            if p.suffix.lower() == ".xml" and parser.has_bills(data):
                readings, bills = parser.parse_green_button(data)
            else:
                readings, bills = parser.parse_file(p), []
        except parser.ParseError as exc:
            print(f"  ! {p}: {exc}", file=sys.stderr)
            continue
        n = st.add(readings, str(p), kind=kind) if readings else 0
        nb = st.add_bills(bills, str(p), kind=kind) if bills else 0
        total += n + nb
        print(f"  imported {n:,} readings" + (f" and {nb} bills" if nb else "") + f" from {p.name}")
    span = st.span()
    if span:
        print(f"{ctx.user().username} now has {st.count():,} readings, "
              f"{parser.to_local(span[0]):%Y-%m-%d} to {parser.to_local(span[1]):%Y-%m-%d}")
    st.close()
    return total


def _date(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


# ---------------------------------------------------------------- commands

def cmd_login(ctx: Ctx, args) -> None:
    mode = "remote" if args.remote else "terminal" if args.terminal else "window" if args.window else "auto"
    download.portal_login(ctx.profile, ctx.portal.get("url", download.DEFAULT_PORTAL_URL), mode=mode,
                          username=args.username or ctx.portal.get("username"), port=args.port,
                          debug_dir=ctx.data_dir / "debug")


def _owner(ctx: Ctx):
    return auth.owner(ctx.conn(), (ctx.cfg.get("web") or {}).get("owner"))


def _identity(ctx: Ctx, u: auth.User) -> tuple[str, str, str]:
    """The account's Alectra details, from the database (moving old config.toml ones there first)."""
    kp = autodownload.key_path(ctx.cfg, ROOT)
    autodownload.ensure_key(kp)
    fernet = autodownload.load_fernet(kp)
    try:
        autodownload.move_config_details(ctx.conn(), fernet, ctx.cfg, _owner(ctx))
        ident = autodownload.saved_identity(ctx.conn(), fernet, u.id)
    except autodownload.SetupError as exc:
        sys.exit(str(exc))
    if not ident:
        sys.exit(f"No Alectra details saved for {u.username}. Add them on the web app's Upload page "
                 f"(Automatic download) or with `gb users set-alectra {u.username}`.")
    return ident


def cmd_download(ctx: Ctx, args) -> None:
    if args.all or args.queued:
        db.init_schema(ctx.conn())
        owner = _owner(ctx)
        fails = autodownload.run(ctx.conn(), ctx.cfg, root=ROOT, data_dir=ctx.data_dir,
                                 mode="all" if args.all else "queued", owner=owner,
                                 rebuild=autodownload.rebuild_dashboard(ctx.conn(), ctx.rates))
        if fails:
            sys.exit(f"{fails} account(s) failed; see above.")
        return
    method = args.method or ctx.cfg.get("method", "gbportal")
    identity = _identity(ctx, ctx.user()) if method == "gbportal" else None
    own = _owner(ctx)
    if ctx.username and not (own and own.id == ctx.user().id):  # someone else's account: don't keep their files
        u = ctx.user()
        n = autodownload.download_into(ctx.conn(), u, identity, cfg=ctx.cfg, data_dir=ctx.data_dir, keep_files=False)
        print(f"{u.username}: {n:,} readings imported.")
        if args.report:
            autodownload.rebuild_dashboard(ctx.conn(), ctx.rates)(u)
        return
    st = ctx.store()
    span = st.span()
    st.close()
    end = _date(args.end) or date.today()
    if args.start:
        start = _date(args.start)
    elif span:  # incremental: re-fetch a few days of overlap; duplicates are merged
        start = parser.to_local(span[1]).date() - timedelta(days=3)
    else:  # first run: Alectra keeps up to ~26 months
        start = end - timedelta(days=int(ctx.portal.get("initial_days", 790)))
    if method == "gbportal":
        paths = download.gbportal_download(
            ctx.data_dir / "browser-gbportal" / f"u{ctx.user().id}", ctx.downloads, ctx.cfg.get("gbportal", {}),
            start=start, end=end, headless=not args.show_browser, debug_dir=ctx.data_dir / "debug",
            ask_code=_ask_code(), identity=identity)
    elif method == "connect":
        client = download.ConnectClient(ctx.cfg.get("connect", {}), ctx.data_dir / "connect-token.json")
        paths = [client.fetch(ctx.downloads, start, end)]
    else:
        paths = [download.portal_download(
            ctx.profile, ctx.downloads, url=ctx.portal.get("url", download.DEFAULT_PORTAL_URL),
            steps=ctx.portal.get("steps"), start=start, end=end,
            username=ctx.portal.get("username"), password=ctx.portal.get("password"),
            headless=not args.show_browser)]
    _import(ctx, paths, kind="download")
    if method == "gbportal" and autodownload.bills_due(ctx.store()):
        try:
            nb = autodownload.fetch_bills(ctx.conn(), ctx.user(), identity, cfg=ctx.cfg, data_dir=ctx.data_dir)
            print(f"Bills: {nb} downloaded.")
        except download.DownloadError as exc:
            print(f"Bills not downloaded: {exc}", file=sys.stderr)
    if args.report:
        cmd_report(ctx, args)


def _ask_code():
    """Prompt for a verification code only when someone is at the terminal."""
    return (lambda: input("Verification code: ")) if sys.stdin.isatty() else None


def cmd_inspect(ctx: Ctx, args) -> None:
    u = ctx.user()
    download.gbportal_download(ctx.data_dir / "browser-gbportal" / f"u{u.id}", ctx.downloads, ctx.cfg.get("gbportal", {}),
                               headless=not args.show_browser, debug_dir=ctx.data_dir / "debug",
                               ask_code=_ask_code(), inspect=True, identity=_identity(ctx, u))


def cmd_connect_auth(ctx: Ctx, args) -> None:
    download.ConnectClient(ctx.cfg.get("connect", {}), ctx.data_dir / "connect-token.json").authorize()


def cmd_import(ctx: Ctx, args) -> None:
    if not _import(ctx, args.paths):
        sys.exit("No readings imported.")


def _load(ctx: Ctx, args):
    st = ctx.store()
    if not (getattr(args, "start", None) or getattr(args, "end", None)):
        delivered, received = dashboards.load_readings(st)
        if not delivered:
            sys.exit(f"No data for {ctx.user().username} yet. Run `gb download` or `gb import <file>` first.")
        return delivered, received, st.last_import()
    start = datetime.combine(_date(args.start), datetime.min.time(), parser.LOCAL_TZ) if getattr(args, "start", None) else None
    end = datetime.combine(_date(args.end), datetime.min.time(), parser.LOCAL_TZ) if getattr(args, "end", None) else None
    delivered = st.readings("delivered", start, end)
    received = st.readings("received", start, end)
    last_import = st.last_import()
    if not delivered:
        sys.exit("No data in the database yet. Run `gb download` or `gb import <file>` first.")
    return delivered, received, last_import


def _analysis(ctx: Ctx, args) -> dict:
    delivered, received, _ = _load(ctx, args)
    return analytics.analyze(delivered, ctx.rates, received)


def cmd_analyze(ctx: Ctx, args) -> None:
    a = _analysis(ctx, args)
    if args.json:
        print(json.dumps({k: v for k, v in a.items() if k != "heatmap"}, indent=2))
        return
    s = a["summary"]
    print(f"\nPeriod: {s['start'][:10]} to {s['end'][:10]}  ({s['days']} days, {s['interval_minutes']}-min data)")
    print(f"Total: {s['total_kwh']:,.0f} kWh   Avg/day: {s['avg_daily_kwh']:.1f} kWh   "
          f"Peak: {s['peak_kw']:.2f} kW at {s['peak_at']}")
    print(f"Always-on load: {s['baseload_kw'] * 1000:.0f} W ({s['always_on_share_pct']:.0f}% of usage)")
    print("\nMonth        kWh   kWh/day      TOU      ULO   Tiered")
    for m in a["monthly"]:
        best = min(m["tou_cost"], m["ulo_cost"], m["tiered_cost"])
        mark = lambda c: "*" if c == best else " "  # noqa: E731
        print(f"{m['month']}{'p' if m['partial'] else ' '} {m['kwh']:8.0f} {m['avg_daily_kwh']:8.1f} "
              f"{m['tou_cost']:8.2f}{mark(m['tou_cost'])}{m['ulo_cost']:8.2f}{mark(m['ulo_cost'])}"
              f"{m['tiered_cost']:8.2f}{mark(m['tiered_cost'])}")
    print("(p = partial month, * = cheapest plan that month; electricity charges only)")
    print("\nPlan totals: " + ", ".join(f"{k} ${v:,.2f}" for k, v in a["plan_totals"].items()))
    plan = ctx.user().current_plan
    if a["seasons"]:
        print(f"\n{'Season':<26}days  kWh/day  vs typical  vs last year  ${plan.upper()}/day")
        for si in a["seasons"]:
            fmt_pct = lambda v: f"{v:+.0f}%" if v is not None else "–"  # noqa: E731
            print(f"{si['label'] + (' (partial)' if si['partial'] else ''):<26}{si['days']:4d} {si['avg_daily_kwh']:8.1f} "
                  f"{fmt_pct(si['vs_typical_pct']):>11} {fmt_pct(si['vs_prev_year_pct']):>13} {si['cost_per_day'][plan]:10.2f}")
        print("Typical day by season: " + ", ".join(
            f"{n['label']} {n['avg_daily_kwh']:.1f} kWh ({n['months']})" for n in a["season_norms"].values()))
    pj = a.get("projection")
    if pj:
        names = {"tou": "TOU", "ulo": "ULO", "tiered": "Tiered"}
        print(f"\nProjection for {pj['month']} ({pj['days_actual']} of {pj['days_in_month']} days in): "
              f"{pj['projected_kwh']:,.0f} kWh (likely {pj['low']['kwh']:,.0f}–{pj['high']['kwh']:,.0f})")
        for p_ in ("tou", "ulo", "tiered"):
            mark = " <- your plan" if p_ == plan else ""
            print(f"  {names[p_]:<7}${pj['projected']['cost'][p_]:8.2f}   (${pj['low']['cost'][p_]:.2f}–${pj['high']['cost'][p_]:.2f}; "
                  f"${pj['to_date']['cost'][p_]:.2f} so far){mark}")
        for ref, lbl in (("prev_month", "last month"), ("last_year", "same month last year")):
            if pj[ref]:
                print(f"  vs {lbl} ({pj[ref]['month']}): {pj[ref]['kwh']:,.0f} kWh, ${pj[ref]['cost'][plan]:.2f} {names[plan]}")
        if pj["backtest_median_error_pct"] is not None:
            print(f"  (backtested on {pj['backtest_months']} past months: median error {pj['backtest_median_error_pct']:.0f}%)")
    print("\nFindings:")
    for line in a["insights"]:
        print(f"  - {line}")


def cmd_report(ctx: Ctx, args) -> None:
    u = ctx.user()
    if not (getattr(args, "start", None) or getattr(args, "end", None)):
        dashboards.get(ctx.conn(), auth.get_user(ctx.conn(), user_id=u.id), ctx.rates, force=True)
        print(f"Dashboard for {u.username} rebuilt (served by `gb serve` at /energy/)")
    delivered, received, last_import = _load(ctx, args)
    a = analytics.analyze(delivered, ctx.rates, received)
    payload = webdata.build(a, delivered, ctx.rates, current_plan=u.current_plan, last_import=last_import)
    payload["site"] = db.get_site(ctx.conn())
    out = Path(getattr(args, "out", None) or ctx.data_dir / "report.html")
    report.render_standalone(payload, out)
    print(f"Standalone report written to {out}")


def cmd_export(ctx: Ctx, args) -> None:
    import csv
    rows = ctx.store().readings(args.direction)
    w = csv.writer(sys.stdout if args.out == "-" else open(args.out, "w", newline=""))
    w.writerow(["start_local", "duration_s", "kwh", "direction"])
    for r in rows:
        w.writerow([parser.to_local(r.start).isoformat(), r.duration, f"{r.kwh:.4f}", r.direction])


def cmd_sample(ctx: Ctx, args) -> None:
    path = sample.generate(Path(args.out or ctx.data_dir / "sample" / "sample-greenbutton.xml"), days=args.days)
    print(f"Wrote synthetic data to {path}")


def cmd_status(ctx: Ctx, args) -> None:
    st = ctx.store()
    span = st.span()
    print(f"Database: {db.describe(ctx.cfg)}, account {ctx.user().username}")
    if span:
        print(f"  {st.count():,} readings, {parser.to_local(span[0]):%Y-%m-%d %H:%M} to "
              f"{parser.to_local(span[1]):%Y-%m-%d %H:%M}")
    else:
        print("  empty")
    method = ctx.cfg.get("method", "gbportal")
    print(f"Download method: {method}")
    if method == "gbportal":
        link = autodownload.link_status(ctx.conn(), None, ctx.user().id)
        print("  Alectra details: " + ("saved in the database (encrypted)" + ("" if link["enabled"] else ", paused")
                                       if link["configured"] else
                                       f"none saved; add them on the Upload page or with `gb users set-alectra {ctx.user().username}`"))
        if any((ctx.cfg.get("gbportal") or {}).get(k) for k in autodownload.CONFIG_KEYS):
            print("  config.toml still has Alectra details under [gbportal]: run `gb db move-alectra`")
    else:
        print(f"  My Alectra session saved: {'yes' if ctx.profile.exists() else 'no (run gb login)'}")
    st.close()



# ---------------------------------------------------------------- first-time setup

def _ask(prompt: str, default: str = "") -> str:
    v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    return v or default


def _toml_str(v: str) -> str:
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _replace_tables(text: str, names: set[str], new_block: str) -> str:
    """Drop the [name] tables (header to next header) from TOML text and append new_block."""
    out, skip = [], False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and not stripped.startswith("[["):
            skip = stripped.strip("[] ") in names
        elif stripped.startswith("[["):
            skip = False
        if not skip:
            out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n\n" + new_block


def cmd_setup(ctx: Ctx, args) -> None:
    if not sys.stdin.isatty():
        sys.exit("Run `gb setup` in a terminal; it asks a few questions.")
    path = ctx.config_path
    print("Home Energy setup\n")
    if path.exists() and (ctx.cfg.get("database") or ctx.cfg.get("mysql")):
        print(f"{path} already has database settings ({db.describe(ctx.cfg)}).")
        if _ask("Replace them? (y/N)", "n").lower() not in ("y", "yes"):
            sys.exit("Nothing changed.")
    choice = args.backend
    while choice not in ("sqlite", "mysql"):
        print("Where should accounts and usage data be stored?\n"
              "  1) SQLite: a single file on this server. Nothing else to install; fine for you and a few friends.\n"
              "  2) MySQL: an existing MySQL/MariaDB server. Better for many users or if you already run MySQL.")
        choice = {"1": "sqlite", "2": "mysql", "sqlite": "sqlite", "mysql": "mysql"}.get(_ask("Choose 1 or 2", "1").lower())

    if choice == "sqlite":
        rel = _ask("SQLite database file", "data/home-energy.db")
        block = ("# Where accounts and usage data are kept: \"sqlite\" (one file) or \"mysql\".\n"
                 f"[database]\nbackend = \"sqlite\"\npath = {_toml_str(rel)}\n")
        new_cfg = {"database": {"backend": "sqlite", "path": rel}}
    else:
        while True:
            m = {"host": _ask("MySQL host", "127.0.0.1"), "port": int(_ask("MySQL port", "3306")),
                 "user": _ask("MySQL user", "home_energy"), "database": _ask("Database name", "homeenergy")}
            m["password"] = getpass.getpass("MySQL password: ")
            new_cfg = {"database": {"backend": "mysql"}, "mysql": m}
            try:
                db.connect(new_cfg).close()
                print("Connected.")
                break
            except db.DBError as exc:
                print(f"  {exc}\n  Check the details (the database and user must already exist) and try again.")
        block = ("# Where accounts and usage data are kept: \"sqlite\" (one file) or \"mysql\".\n"
                 "[database]\nbackend = \"mysql\"\n\n"
                 "# GB_MYSQL_PASSWORD in the environment overrides the password.\n"
                 f"[mysql]\nhost = {_toml_str(m['host'])}\nport = {m['port']}\nuser = {_toml_str(m['user'])}\n"
                 f"password = {_toml_str(m['password'])}\ndatabase = {_toml_str(m['database'])}\n")

    base = path.read_text() if path.exists() else (ROOT / "config.example.toml").read_text()
    path.write_text(_replace_tables(base, {"database", "mysql"}, block))
    os.chmod(path, 0o600)
    print(f"Saved {path} (readable only by you).")

    ctx.cfg = load_config(path)
    ctx._conn = None
    cmd_db(ctx, argparse.Namespace(action="init", sqlite=None))

    if not auth.list_users(ctx.conn()):
        print("\nCreate your administrator account.")
        while True:
            try:
                name = auth.check_username(_ask("Username"))
                if auth.get_user(ctx.conn(), username=name):
                    raise auth.AuthError("That username is taken.")
                u = auth.create_user(ctx.conn(), name, _prompt_password(), is_admin=True)
                break
            except auth.AuthError as exc:
                print(f"  {exc}")
        print(f"Created {u.username} (admin).")
    print("\nNext steps:\n"
          "  ./gb db migrate-sqlite          bring over data from an old data/usage.db (if you have one)\n"
          "  sudo ./deploy/install-nginx.sh --domain example.com   publish the web app\n"
          "  ./gb invite                     the code friends need to sign up")

# ---------------------------------------------------------------- database, users, web app

def cmd_db(ctx: Ctx, args) -> None:
    if args.action == "init":
        db.init_schema(ctx.conn())
        print(f"Tables ready in {db.describe(ctx.cfg)} (users, sessions, readings, imports, reports, alectra_links, settings).")
        kp = autodownload.key_path(ctx.cfg, ROOT)
        if autodownload.ensure_key(kp):
            print(f"Created the encryption key for saved Alectra details: {kp} (back it up; without it they can't be read)")
        if not db.get_setting(ctx.conn(), "invite_code"):
            code = auth.new_invite_code()
            db.set_setting(ctx.conn(), "invite_code", code)
            print(f"Invite code for sign-ups: {code}   (change it with `gb invite --new`)")
    elif args.action == "move-alectra":
        db.init_schema(ctx.conn())
        kp = autodownload.key_path(ctx.cfg, ROOT)
        autodownload.ensure_key(kp)
        try:
            found = autodownload.move_config_details(ctx.conn(), autodownload.load_fernet(kp), ctx.cfg, _owner(ctx),
                                                     config_path=ctx.config_path)
        except autodownload.SetupError as exc:
            sys.exit(f"Not moved: {exc}")
        if not found and not any((ctx.cfg.get("gbportal") or {}).get(k) for k in autodownload.CONFIG_KEYS):
            print("config.toml has no Alectra details; nothing to move.")
    elif args.action == "where":  # for the installer: folder the web app must be able to write to
        print(db.sqlite_path(ctx.cfg).parent if db.backend(ctx.cfg) == "sqlite" else "")
    elif args.action == "migrate-sqlite":
        db.init_schema(ctx.conn())
        src = Path(args.sqlite or ctx.sqlite_path)
        if not src.exists():
            sys.exit(f"{src} not found.")
        u = ctx.user()
        old = SQLiteStore(src)
        readings = old.all_readings()
        old.close()
        n = Store(ctx.conn(), u.id).add(readings, src.name, kind="migration")
        print(f"Copied {n:,} readings from {src} into {u.username}'s account.")
        cmd_report(ctx, argparse.Namespace(start=None, end=None, out=None))


def _prompt_password(label: str = "Password") -> str:
    if not sys.stdin.isatty():
        sys.exit("Run this in a terminal (the password is prompted).")
    while True:
        pw = getpass.getpass(f"{label} ({auth.PASSWORD_RULE}): ")
        if getpass.getpass("Again: ") == pw:
            return pw
        print("They don't match; try again.")


def cmd_users(ctx: Ctx, args) -> None:
    c = ctx.conn()
    db.init_schema(c)
    if args.action == "list":
        rows = auth.list_users(c)
        if not rows:
            print("No users yet. Create yours with `gb users add NAME --admin`.")
            return
        with c.cursor() as cur:
            cur.execute("SELECT user_id, enabled, last_status FROM alectra_links")
            auto = {uid: ("on" if en else "paused") + (f" ({st})" if st else "") for uid, en, st in cur.fetchall()}
        print(f"{'user':<20}{'role':<9}{'hours of data':>14}  {'data to':<12}{'auto download':<16}{'created':<18}last login")
        for r in rows:
            last = parser.to_local(datetime.fromtimestamp(r["last_reading"], tz=timezone.utc)).strftime("%Y-%m-%d") \
                if r["last_reading"] else "–"
            role = "blocked" if r["blocked"] else "admin" if r["is_admin"] else ""
            print(f"{r['username']:<20}{role:<9}{r['hours']:>14,}  {last:<12}{auto.get(r['id'], '–'):<16}"
                  f"{db.as_dt(r['created_at']):%Y-%m-%d %H:%M}  "
                  f"{db.as_dt(r['last_login_at']).strftime('%Y-%m-%d %H:%M') if r['last_login_at'] else '–'}")
        return
    if not args.name:
        sys.exit("Give a username.")
    if args.action == "add":
        try:
            u = auth.create_user(c, args.name, _prompt_password(), is_admin=args.admin)
        except auth.AuthError as exc:
            sys.exit(str(exc))
        print(f"Created {u.username}{' (admin)' if u.is_admin else ''}.")
        return
    u = auth.get_user(c, username=args.name)
    if not u:
        sys.exit(f"No user named {args.name!r}.")
    if args.action == "reset-password":
        temp = auth.generate_password()
        auth.set_password(c, u.id, temp, must_change=True)
        print(f"Temporary password for {u.username}: {temp}")
        print("They'll be asked to choose a new one when they log in. Their other sessions were logged out.")
    elif args.action == "delete":
        if input(f"Delete {u.username} and all their data? Type the username to confirm: ").strip() != u.username:
            sys.exit("Not deleted.")
        auth.delete_user(c, u.id)
        print(f"Deleted {u.username}.")
    elif args.action == "set-alectra":
        print(f"Alectra Green Button details for {u.username} (from their bill). They'll be stored encrypted and used "
              "to download their usage daily.")
        try:
            d = autodownload.clean_details(input("Account name: "), input("Account number (10 digits): "),
                                           input("Phone number: "))
            fernet = autodownload.load_fernet(autodownload.key_path(ctx.cfg, ROOT))
        except autodownload.SetupError as exc:
            sys.exit(str(exc))
        autodownload.save_link(c, fernet, u.id, d, set_by="admin")
        print(f"Saved. The first download is queued (runs within ~10 minutes with the queue timer, or now with "
              f"`gb download --queued`). {u.username} sees the status on their Upload page.")
    elif args.action == "clear-alectra":
        autodownload.delete_link(c, u.id)
        print(f"Removed {u.username}'s saved Alectra details; their existing data stays.")
    elif args.action in ("block", "unblock"):
        auth.set_blocked(c, u.id, args.action == "block")
        print(f"{u.username} is {'blocked: they were logged out, can' + chr(39) + 't log in and aren' + chr(39) + 't downloaded for' if args.action == 'block' else 'unblocked'}.")
    elif args.action in ("make-admin", "remove-admin"):
        auth.set_admin(c, u.id, args.action == "make-admin")
        print(f"{u.username} is {'now' if args.action == 'make-admin' else 'no longer'} an admin.")


def cmd_site(ctx: Ctx, args) -> None:
    c = ctx.conn()
    db.init_schema(c)
    if args.reset:
        args.title, args.subtitle = db.DEFAULT_SITE["title"], db.DEFAULT_SITE["subtitle"]
    if args.title is not None or args.subtitle is not None:
        cur = db.get_site(c)
        try:
            db.set_site(c, cur["title"] if args.title is None else args.title,
                        cur["subtitle"] if args.subtitle is None else args.subtitle)
        except ValueError as exc:
            sys.exit(str(exc))
    s = db.get_site(c)
    print(f"Title:    {s['title']}\nSubtitle: {s['subtitle'] or '(none)'}")


def cmd_invite(ctx: Ctx, args) -> None:
    c = ctx.conn()
    db.init_schema(c)
    if args.new or args.set:
        db.set_setting(c, "invite_code", args.set or auth.new_invite_code())
    elif args.off:
        with c.cursor() as cur:
            cur.execute("DELETE FROM settings WHERE name='invite_code'")
        print("Sign-ups are closed (no invite code).")
        return
    code = db.get_setting(c, "invite_code")
    print(f"Invite code: {code}" if code else "Sign-ups are closed. Open them with `gb invite --new`.")


def cmd_serve(ctx: Ctx, args) -> None:
    from . import server
    server.serve(ctx.cfg, host=args.host, port=args.port)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="gb", description="Alectra Green Button downloader and usage analytics")
    ap.add_argument("--config", default=str(ROOT / "config.toml"))
    ap.add_argument("--data-dir", help="use a different data folder (e.g. 'demo' to keep sample data apart)")
    ap.add_argument("--web-dir", help=argparse.SUPPRESS)  # no longer used: the app is served by `gb serve`
    ap.add_argument("--user", help="account to work on (default: [web] owner in config.toml, else the only admin)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("login", help="sign in to My Alectra once; saves the session for later downloads",
                       description="Sign in to My Alectra and save the session. Without a display (e.g. over SSH) "
                                   "the default is --terminal.")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--terminal", action="store_true", help="headless; type username/password/code in this terminal")
    g.add_argument("--remote", action="store_true", help="headless; drive it from Chrome on your computer via an SSH tunnel")
    g.add_argument("--window", action="store_true", help="visible browser window (needs a display)")
    p.add_argument("--username", help="My Alectra username (otherwise prompted, or ALECTRA_USERNAME)")
    p.add_argument("--port", type=int, default=9222, help="remote-debugging port for --remote (default 9222)")

    p = sub.add_parser("download", help="download new Green Button data and import it")
    p.add_argument("--method", choices=["gbportal", "portal", "connect"],
                   help="gbportal = Alectra Green Button portal (account name/number/phone; default), "
                        "portal = My Alectra (username/password), connect = Connect My Data API")
    p.add_argument("--start", help="YYYY-MM-DD (default: since last download)")
    p.add_argument("--end", help="YYYY-MM-DD (default: today)")
    p.add_argument("--show-browser", action="store_true", help="run the browser visibly (debugging)")
    p.add_argument("--report", action="store_true", help="regenerate the HTML report afterwards")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true", help="every account with automatic download on (daily timer)")
    g.add_argument("--queued", action="store_true", help="only accounts that pressed 'Download now' (queue timer)")

    p = sub.add_parser("inspect", help="sign in to the Green Button portal and record the page you land on "
                                       "(screenshot + list of controls), without downloading")
    p.add_argument("--show-browser", action="store_true")

    sub.add_parser("connect-auth", help="authorise Green Button Connect My Data (OAuth)")

    p = sub.add_parser("import", help="import Green Button XML/CSV/ZIP files or folders")
    p.add_argument("paths", nargs="+")

    for name, hlp in (("analyze", "print a usage summary"), ("report", "rebuild the web app (web/) and the standalone HTML report")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("--start", help="only analyse from this date (YYYY-MM-DD)")
        p.add_argument("--end", help="only analyse before this date (YYYY-MM-DD)")
        if name == "analyze":
            p.add_argument("--json", action="store_true")
        else:
            p.add_argument("--out", help="output file (default data/report.html)")

    p = sub.add_parser("export", help="export readings as CSV")
    p.add_argument("--out", default="-")
    p.add_argument("--direction", default="delivered", choices=["delivered", "received"])

    p = sub.add_parser("sample", help="generate a synthetic Green Button XML file for testing")
    p.add_argument("--out", help="default: <data dir>/sample/sample-greenbutton.xml")
    p.add_argument("--days", type=int, default=400)

    sub.add_parser("status", help="show what data is stored")

    p = sub.add_parser("setup", help="first-time setup: choose SQLite or MySQL, create the tables and your admin account")
    p.add_argument("--backend", choices=["sqlite", "mysql"], help="skip the question")

    p = sub.add_parser("db", help="database: create tables (init), copy an old data/usage.db into an account "
                       "(migrate-sqlite), move Alectra details from config.toml into the database (move-alectra)")
    p.add_argument("action", choices=["init", "migrate-sqlite", "where", "move-alectra"])
    p.add_argument("--sqlite", help="SQLite file to copy (default: data/usage.db)")

    p = sub.add_parser("users", help="manage web accounts")
    p.add_argument("action", choices=["list", "add", "reset-password", "delete", "make-admin", "remove-admin",
                                      "set-alectra", "clear-alectra", "block", "unblock"])
    p.add_argument("name", nargs="?")
    p.add_argument("--admin", action="store_true", help="with add: make the account an admin")

    p = sub.add_parser("site", help="show or change the web app's title and subtitle")
    p.add_argument("--title", help="e.g. \"Smith Family Energy\" (1-40 characters)")
    p.add_argument("--subtitle", help="shown under the title (up to 60 characters; \"\" for none)")
    p.add_argument("--reset", action="store_true", help="back to Home Energy / Green Button")

    p = sub.add_parser("invite", help="show or change the sign-up invite code")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--new", action="store_true", help="generate a new code (the old one stops working)")
    g.add_argument("--set", metavar="CODE", help="use this code")
    g.add_argument("--off", action="store_true", help="close sign-ups")

    p = sub.add_parser("serve", help="run the web app (behind nginx at /energy/)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8740)

    args = ap.parse_args(argv)
    ctx = Ctx(args)
    try:
        {"login": cmd_login, "download": cmd_download, "inspect": cmd_inspect, "connect-auth": cmd_connect_auth, "import": cmd_import,
         "analyze": cmd_analyze, "report": cmd_report, "export": cmd_export, "sample": cmd_sample,
         "status": cmd_status, "setup": cmd_setup, "db": cmd_db, "users": cmd_users, "invite": cmd_invite, "site": cmd_site,
         "serve": cmd_serve}[args.cmd](ctx, args)
    except download.DownloadError as exc:
        sys.exit(f"Download failed: {exc}")
    except db.DBError as exc:
        sys.exit(str(exc))
    except BrokenPipeError:  # e.g. `gb export | head`
        sys.stderr.close()


if __name__ == "__main__":
    main()
