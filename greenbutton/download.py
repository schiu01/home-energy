"""Automatic download of Green Button data from Alectra Utilities.

Two methods:

1. ``portal``: "Download My Data" through the My Alectra web portal, driven by
   a real (headless) Chromium browser via Playwright. You sign in once with
   ``gb login`` (in the terminal, through an SSH tunnel, or in a window); the
   browser profile keeps the session so later runs, e.g. from cron, run unattended.
   If the session expires and credentials are configured, it signs in again.

2. ``connect``: "Connect My Data", the standardised ESPI OAuth 2.0 API. This
   requires registering as a third party with Alectra, which gives you a
   client id/secret and the endpoint URLs. Once authorised (``gb connect-auth``)
   it can fetch data with no browser at all.

The portal's page layout is not under our control. The default steps look for
buttons and links by their visible text; if Alectra changes the site, adjust
``[portal] steps`` in config.toml. Each failed run saves a screenshot and the
page HTML to data/debug/ to show what the browser saw.
"""

from __future__ import annotations

import base64
import getpass
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DEFAULT_PORTAL_URL = "https://myalectra.alectrautilities.com/"

# Default portal steps. Each step is a dict with an "action":
#   goto     {url}
#   click    {text | selector, optional: true}
#   select   {selector, label}            choose an option in a <select>
#   choose   {text}                       click a radio/option label (e.g. "XML")
#   fill     {selector, value}            value may use {start} / {end} (YYYY-MM-DD) / {start_mdy} / {end_mdy}
#   wait     {ms}
#   download {text | selector}            click and capture the resulting file download
DEFAULT_STEPS: list[dict] = [
    {"action": "click", "text": r"usage( data)?", "optional": True},
    {"action": "click", "text": r"green button", "optional": True},
    {"action": "choose", "text": r"xml|espi", "optional": True},
    {"action": "fill", "selector": "input[name*='start' i], input[id*='start' i], input[id*='from' i]",
     "value": "{start_mdy}", "optional": True},
    {"action": "fill", "selector": "input[name*='end' i], input[id*='end' i], input[id*='to' i]",
     "value": "{end_mdy}", "optional": True},
    {"action": "download", "text": r"^(download|export|submit|download my data|green button download my data)$"},
]


class DownloadError(RuntimeError):
    pass


def _playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise DownloadError("Playwright is not installed. Run: pip install playwright && "
                            "python -m playwright install chromium") from exc
    return sync_playwright


def _fmt(value: str, start: date, end: date) -> str:
    return value.format(start=start.isoformat(), end=end.isoformat(),
                        start_mdy=start.strftime("%m/%d/%Y"), end_mdy=end.strftime("%m/%d/%Y"),
                        start_md=f"{start.month}/{start.day}/{start.year}", end_md=f"{end.month}/{end.day}/{end.year}")


# Captures files that a page "saves" through JavaScript, so nothing depends on a browser
# download or a Save-As dialog: wraps window.saveFile(name, content) (used by the Green
# Button portal) and stubs window.showSaveFilePicker.
CAPTURE_JS = r"""() => {
  if (window.__gbHooked) return; window.__gbHooked = true; window.__gbFiles = [];
  const asText = async c => typeof c === 'string' ? c : (c instanceof Blob ? await c.text()
      : (c && c.data !== undefined ? asText(c.data) : new TextDecoder().decode(c)));
  window.saveFile = function (file, content) { window.__gbFiles.push({name: String(file || ''), content: String(content)}); };
  window.showSaveFilePicker = async (opts) => {
    const name = (opts && opts.suggestedName) || 'greenbutton.xml', chunks = [];
    return {name, createWritable: async () => ({
      write: async d => { chunks.push(d); },
      close: async () => { const parts = []; for (const c of chunks) parts.push(await asText(c));
                           window.__gbFiles.push({name, content: parts.join('')}); }})};
  };
}"""


def _locate(page, step: dict, default_pick: str = "first"):
    """Find the element for a step. Only visible elements count. `pick` chooses among
    several matches: "first", or "last" (dialog/confirm buttons usually come after the
    button that opened them in the page)."""
    pick = step.get("pick", default_pick)
    if "selector" in step:
        loc = page.locator(step["selector"]).locator("visible=true")
    else:
        rx = re.compile(step["text"], re.I)
        loc = None
        for role in ("button", "link", "menuitem", "tab", "radio", "option"):
            cand = page.get_by_role(role, name=rx).locator("visible=true")
            if cand.count():
                loc = cand
                break
        if loc is None:
            styled = page.locator("a, [class*='btn'], [onclick]").filter(has_text=rx).locator("visible=true")
            loc = styled if styled.count() else page.get_by_text(rx).locator("visible=true")
    return loc.last if pick == "last" else loc.first


# ---------------------------------------------------------------- browser + sign-in

USER_SEL = ("#username, input[name='username'], input[type='email'], input[autocomplete='username'], "
            "input[id*='user' i], input[name*='user' i], input[id*='email' i], input[id*='signin' i]")
PASS_SEL = "input[type='password']"
OTP_SEL = ("input[autocomplete='one-time-code'], input[name*='otp' i], input[id*='otp' i], "
           "input[name*='code' i], input[id*='code' i], input[name*='verif' i], input[id*='verif' i]")
SUBMIT_RX = re.compile(r"^\s*(log ?in|sign ?in|continue|next|submit|verify)\s*$", re.I)
ERROR_RX = re.compile(r"invalid|incorrect|not recogni[sz]ed|locked|try again|captcha|robot|failed|error", re.I)


def _launch(p, profile_dir: Path, headless: bool, extra_args: list[str] | None = None):
    """Open the persistent browser profile. Every command uses this, so the session
    cookies saved at sign-in are always used with the same browser settings."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile_dir, 0o700)
    args = list(extra_args or [])
    ctx = p.chromium.launch_persistent_context(
        str(profile_dir), headless=headless, accept_downloads=True, args=args,
        viewport={"width": 1280, "height": 900}, locale="en-CA", timezone_id="America/Toronto")
    if headless:
        # Present the same browser identity as a normal desktop Chrome, so a session
        # created in one mode keeps working in the other.
        ua = ctx.pages[0].evaluate("navigator.userAgent") if ctx.pages else None
        if ua and "HeadlessChrome" in ua:
            ctx.close()
            args.append(f"--user-agent={ua.replace('HeadlessChrome', 'Chrome')}")
            ctx = p.chromium.launch_persistent_context(
                str(profile_dir), headless=True, accept_downloads=True, args=args,
                viewport={"width": 1280, "height": 900}, locale="en-CA", timezone_id="America/Toronto")
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    return ctx, page


def _visible(page, selector: str):
    loc = page.locator(selector).locator("visible=true")
    return loc.first if loc.count() else None


def _looks_like_login(page) -> bool:
    return _visible(page, PASS_SEL) is not None or "#/login" in page.url


def _find_clickable(page, rx):
    """A visible button-like element whose text matches rx. Falls back from real
    buttons/links to any element styled as one, e.g. <a class="btn"> without an href,
    which has no link role."""
    for cand in (page.get_by_role("button", name=rx), page.get_by_role("link", name=rx),
                 page.locator("a, button, input[type=submit], input[type=button], [class*='btn'], [onclick]").filter(has_text=rx)):
        cand = cand.locator("visible=true")
        if cand.count():
            return cand.first
    raise DownloadError(f"couldn't find a visible button matching {rx.pattern!r}")


def _click_submit(page, near=None) -> None:
    try:
        _find_clickable(page, SUBMIT_RX).click()
    except DownloadError:
        if near is None:
            raise
        near.press("Enter")


def _fill_credentials(page, username: str, password: str) -> None:
    page.wait_for_selector(USER_SEL, state="visible", timeout=45_000)
    page.locator(USER_SEL).locator("visible=true").first.fill(username)
    pw = _visible(page, PASS_SEL)
    if pw is None:  # two-step forms: username, Next, then password
        _click_submit(page)
        page.wait_for_selector(PASS_SEL, state="visible", timeout=30_000)
        pw = _visible(page, PASS_SEL)
    pw.fill(password)
    remember = page.get_by_text(re.compile(r"remember me|keep me (signed|logged) in", re.I)).locator("visible=true")
    if remember.count():
        try:
            box = page.get_by_role("checkbox", name=re.compile(r"remember|keep me", re.I))
            if not (box.count() and box.first.is_checked()):
                remember.first.click()
        except Exception:
            pass
    _click_submit(page, near=pw)


def _await_result(page, timeout_s: int = 60) -> tuple[str, str]:
    """Wait for the sign-in outcome: ("ok"|"otp"|"error"|"timeout", detail)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        if _visible(page, OTP_SEL) is not None and _visible(page, PASS_SEL) is None:
            return "otp", ""
        if not _looks_like_login(page):
            page.wait_for_load_state("networkidle", timeout=30_000)
            return "ok", page.url
        for sel in ("[role='alert']", ".error", ".alert", "[class*='error' i]", "[class*='helper' i]"):
            for t in page.locator(sel).locator("visible=true").all_inner_texts():
                if t.strip() and ERROR_RX.search(t):
                    return "error", t.strip()[:300]
    return "timeout", ""


def _save_debug(page, debug_dir: Path, tag: str, log=print) -> None:
    debug_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        page.screenshot(path=str(debug_dir / f"{stamp}-{tag}.png"), full_page=True)
        (debug_dir / f"{stamp}-{tag}.html").write_text(page.content())
        log(f"Saved a screenshot of what the browser saw: {debug_dir}/{stamp}-{tag}.png")
    except Exception:
        pass


def _sign_in(page, username: str, password: str, *, ask_code=None, log=print) -> None:
    """Sign in on an already-open login page. ask_code() returns an MFA code, or None if
    nobody can answer (unattended runs)."""
    _fill_credentials(page, username, password)
    status, detail = _await_result(page)
    if status == "otp":
        if ask_code is None:
            raise DownloadError("My Alectra asked for a verification code. Run `gb login` to sign in interactively.")
        code = ask_code()
        otp = _visible(page, OTP_SEL)
        otp.fill(code.strip())
        _click_submit(page, near=otp)
        status, detail = _await_result(page)
    if status == "ok":
        return
    if status == "error":
        raise DownloadError(f"My Alectra rejected the sign-in: {detail}")
    raise DownloadError("Sign-in didn't complete. The site may have shown a CAPTCHA challenge; "
                        "try `gb login --remote` to sign in yourself through an SSH tunnel.")


def _try_login(page, username: str | None, password: str | None, log) -> None:
    """Used by unattended downloads when the saved session has expired."""
    if not _looks_like_login(page):
        return
    if not (username and password):
        raise DownloadError("The saved session has expired. Run `gb login` to sign in again "
                            "(or set ALECTRA_USERNAME / ALECTRA_PASSWORD for automatic re-login).")
    log("Session expired; signing in with ALECTRA_USERNAME / ALECTRA_PASSWORD")
    _sign_in(page, username, password, ask_code=None, log=log)


def has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) or os.name == "nt" or sys.platform == "darwin"


def portal_login(profile_dir: Path, url: str = DEFAULT_PORTAL_URL, *, mode: str = "auto",
                 username: str | None = None, port: int = 9222, debug_dir: Path | None = None) -> None:
    """Sign in once and keep the session in profile_dir.

    mode "terminal": headless browser; you type username/password (and any verification
                     code) in this terminal. Works over plain SSH.
    mode "remote":   headless browser you control from Chrome on your own computer through
                     an SSH tunnel (chrome://inspect). Use it if a CAPTCHA appears.
    mode "window":   a visible browser window (needs a display).
    mode "auto":     "window" if a display is available, otherwise "terminal".
    """
    if mode == "auto":
        mode = "window" if has_display() else "terminal"
    debug_dir = debug_dir or profile_dir.parent / "debug"
    with _playwright()() as p:
        if mode == "window":
            ctx, page = _launch(p, profile_dir, headless=False)
            page.goto(url)
            print("Sign in to My Alectra in the browser window (tick 'Remember Me').")
            input("When you can see your account dashboard, press Enter here... ")
        elif mode == "remote":
            ctx, page = _launch(p, profile_dir, headless=True,
                                extra_args=[f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1"])
            page.goto(url, wait_until="networkidle", timeout=90_000)
            # The address you SSH'd to (from $SSH_CONNECTION), else this machine's hostname.
            ssh_conn = os.environ.get("SSH_CONNECTION", "").split()
            host = ssh_conn[2] if len(ssh_conn) >= 3 else socket.gethostname()
            user = os.environ.get("USER", "you")
            print(f"""
A browser is running on this server with remote control on 127.0.0.1:{port} (not reachable from the network).

On YOUR computer (one with a screen and Google Chrome):
  1. Open a tunnel:   ssh -N -L {port}:127.0.0.1:{port} {user}@{host}
  2. In Chrome, go to chrome://inspect/#devices
  3. Click "Configure...", add  localhost:{port}, tick "Discover network targets", click Done
  4. Under "Remote Target", find "My Alectra" and click "inspect"
  5. A window opens with a live view of the page. Sign in there (tick Remember Me; solve any CAPTCHA)

When you can see your account dashboard, come back here and press Enter.""")
            input()
        else:  # terminal
            ctx, page = _launch(p, profile_dir, headless=True)
            print("Opening My Alectra (headless)...")
            page.goto(url, wait_until="networkidle", timeout=90_000)
            if _looks_like_login(page):
                username = username or os.environ.get("ALECTRA_USERNAME") or input("My Alectra username: ").strip()
                password = os.environ.get("ALECTRA_PASSWORD") or getpass.getpass("My Alectra password: ")
                print("Signing in...")
                try:
                    _sign_in(page, username, password,
                             ask_code=lambda: input("Verification code (check your email/phone): "))
                except DownloadError:
                    _save_debug(page, debug_dir, "login")
                    ctx.close()
                    raise
                finally:
                    password = None
            else:
                print("Already signed in.")
        try:
            page.wait_for_load_state("networkidle", timeout=20_000)
        except Exception:
            pass
        ok = not _looks_like_login(page)
        if not ok:
            _save_debug(page, debug_dir, "login")
        ctx.close()
    if not ok:
        raise DownloadError("Still on the sign-in page, so the session was not saved. "
                            + ("Try `gb login --remote`." if mode != "remote" else "Please try again."))
    print(f"Signed in. Session saved to {profile_dir}; `gb download` will reuse it.")


def _run_steps(page, steps: list[dict], start: date, end: date, out_dir: Path, log,
               relogin=None) -> Path:
    """Run click/fill/download steps on an open page. Returns the downloaded file."""
    for i, step in enumerate(steps, 1):
        action = step["action"]
        optional = step.get("optional", False)
        try:
            if action == "goto":
                page.goto(step["url"], wait_until="networkidle")
                if relogin:
                    relogin()
            elif action == "wait":
                if "selector" in step:
                    page.wait_for_selector(step["selector"], state="visible", timeout=step.get("timeout", 45_000))
                page.wait_for_timeout(step.get("ms", 500))
            elif action == "check":
                # Custom checkboxes (e.g. Radzen): click `selector` unless `input` is already checked.
                inp = page.locator(step["input"]).first
                is_on = lambda: inp.evaluate("e => e.checked || e.value === 'true' || e.getAttribute('aria-checked') === 'true'")
                if not is_on():
                    page.locator(step["selector"]).locator("visible=true").first.click()
                    page.wait_for_timeout(500)
                if not is_on():
                    raise DownloadError(f"checkbox {step['input']} did not become checked")
            elif action in ("click", "choose"):
                loc = _locate(page, step)
                loc.click(timeout=step.get("timeout", 15_000))
                page.wait_for_load_state("networkidle", timeout=60_000)
                page.wait_for_timeout(step.get("settle_ms", 500))  # let SPA/Blazor re-render
            elif action == "select":
                page.locator(step["selector"]).locator("visible=true").first.select_option(label=re.compile(step["label"], re.I)
                                                                                         if step.get("regex") else step["label"])
            elif action == "fill":
                loc = _locate(page, step)
                value = _fmt(step["value"], start, end)
                loc.fill(value, timeout=step.get("timeout", 5_000))
                loc.dispatch_event("change")
                loc.press("Tab")
                page.wait_for_timeout(step.get("settle_ms", 600))
                shown = loc.input_value()
                if step.get("verify", True) and _digits(shown) != _digits(value):
                    raise DownloadError(f"field {step.get('selector', step.get('text'))} shows {shown!r} after typing {value!r}")
            elif action == "download":
                # Accept either a real browser download or a file saved via JavaScript.
                downloads: list = []
                page.on("download", lambda d: downloads.append(d))
                page.evaluate(CAPTURE_JS)
                _locate(page, step, step.get("pick", "last")).click(timeout=step.get("click_timeout", 15_000))
                log("  waiting for the file (the portal can take a while for long date ranges)...")
                deadline = time.time() + step.get("timeout", 300_000) / 1000
                stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
                while time.time() < deadline:
                    page.wait_for_timeout(1000)
                    if downloads:
                        dl = downloads[0]
                        target = out_dir / f"{stamp}-{dl.suggested_filename or 'greenbutton.xml'}"
                        dl.save_as(target)
                        log(f"Saved {target}")
                        return target
                    files = page.evaluate("() => (window.__gbFiles || []).splice(0)")
                    if files:
                        f = files[0]
                        name = re.sub(r"[^\w.\-]+", "_", f["name"]) or "greenbutton.xml"
                        target = out_dir / f"{stamp}-{name}"
                        target.write_text(f["content"], encoding="utf-8")
                        log(f"Saved {target} ({len(f['content']):,} characters)")
                        return target
                    err = page.locator("#blazor-error-ui").locator("visible=true")
                    if err.count():
                        raise DownloadError("the portal reported an error after clicking download "
                                            "(the date range may be too long or outside what it keeps)")
                raise DownloadError("timed out waiting for the file")
            else:
                raise DownloadError(f"unknown step action {action!r}")
            log(f"  step {i} ({action}) ok")
        except DownloadError:
            raise
        except Exception as exc:  # playwright timeouts etc.
            if optional:
                log(f"  step {i} ({action}) skipped: {type(exc).__name__}")
                continue
            raise DownloadError(f"step {i} {step} failed: {str(exc).splitlines()[0]}") from exc
    raise DownloadError("no download step was reached")


def portal_download(profile_dir: Path, out_dir: Path, *, url: str = DEFAULT_PORTAL_URL,
                    steps: list[dict] | None = None, start: date | None = None, end: date | None = None,
                    username: str | None = None, password: str | None = None, headless: bool = True,
                    debug_dir: Path | None = None, log=print) -> Path:
    """Download a Green Button file from the My Alectra portal. Returns the saved file path."""
    end = end or date.today()
    start = start or end - timedelta(days=60)
    out_dir.mkdir(parents=True, exist_ok=True)
    debug_dir = debug_dir or out_dir.parent / "debug"
    username = username or os.environ.get("ALECTRA_USERNAME")
    password = password or os.environ.get("ALECTRA_PASSWORD")
    with _playwright()() as p:
        ctx, page = _launch(p, profile_dir, headless=headless)
        try:
            log(f"Opening {url}")
            page.goto(url, wait_until="networkidle", timeout=90_000)
            _try_login(page, username, password, log)
            return _run_steps(page, steps or DEFAULT_STEPS, start, end, out_dir, log,
                              relogin=lambda: _try_login(page, username, password, log))
        except Exception:
            _save_debug(page, debug_dir, "download", log)
            raise
        finally:
            ctx.close()


# ============================================================== Alectra Green Button portal
# https://alectrautilitiesgbportal.savagedata.com/: sign in with the account name, account
# number and phone number from your bill (no password, no CAPTCHA), then download.

DEFAULT_GB_PORTAL_URL = "https://alectrautilitiesgbportal.savagedata.com/"
GB_NAME_SEL = "#account-name, input[id*='account-name' i], input[placeholder*='Account Name' i]"
GB_NUMBER_SEL = "#idAccountNumber, input[id*='accountnumber' i], input[placeholder*='Account Number' i]"
GB_PHONE_SEL = "input[name='Phone'], input[type='tel'], input[placeholder*='000' i]"

# After sign-in. Kept generic (labels/roles, not IDs) because the page behind the sign-in
# couldn't be inspected when this was written; override with [gbportal] steps in config.toml.
# `gb gbportal-inspect` shows what the page offers.
DEFAULT_GB_STEPS: list[dict] = [
    # Landing page: "Download My Data" is an image inside <a href="DownloadMyData">.
    {"action": "click", "selector": "a[href*='DownloadMyData' i]"},
    {"action": "wait", "selector": "#start", "ms": 1500},
    # Radzen date pickers with typeable text boxes, shown as M/d/yyyy.
    {"action": "fill", "selector": "#start", "value": "{start_md}"},
    {"action": "fill", "selector": "#end", "value": "{end_md}"},
    # Only interval usage; billing and account information aren't needed.
    {"action": "check", "input": "#chkElectUsageData", "selector": "div.rz-chkbox:has(#chkElectUsageData)"},
    # The download icon in the account row (desktop table layout).
    {"action": "download", "selector": "#dataTable tbody button.btn", "pick": "first"},
]


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def _gb_identity(cfg: dict) -> tuple[str, str, str]:
    name = os.environ.get("ALECTRA_ACCOUNT_NAME") or cfg.get("account_name", "")
    number = _digits(os.environ.get("ALECTRA_ACCOUNT_NUMBER") or str(cfg.get("account_number", "")))
    phone = _digits(os.environ.get("ALECTRA_PHONE") or str(cfg.get("phone", "")))
    return name.strip(), number, phone


def _gb_sign_in(page, name: str, number: str, phone: str, *, ask_code=None, log=print) -> None:
    missing = [k for k, v in (("account_name", name), ("account_number", number), ("phone", phone)) if not v]
    if missing:
        raise DownloadError("Set " + ", ".join(missing) + " under [gbportal] in config.toml (or ALECTRA_ACCOUNT_NAME, "
                            "ALECTRA_ACCOUNT_NUMBER, ALECTRA_PHONE). They're on your Alectra bill.")
    if len(number) != 10:
        log(f"Warning: the account number has {len(number)} digits; the portal expects 10.")
    if len(phone) == 11 and phone.startswith("1"):
        phone = phone[1:]
    page.wait_for_selector(GB_NUMBER_SEL, state="visible", timeout=45_000)
    page.locator(GB_NAME_SEL).locator("visible=true").first.fill(name)
    page.locator(GB_NUMBER_SEL).locator("visible=true").first.fill(number)
    ph = page.locator(GB_PHONE_SEL).locator("visible=true").first
    ph.click()
    ph.fill("")
    ph.press_sequentially(phone, delay=40)  # the field applies a (000) 000-0000 mask as you type
    page.wait_for_timeout(300)
    log("Signing in to the Green Button portal...")
    _find_clickable(page, re.compile(r"^\s*sign ?in\s*$", re.I)).click()

    deadline = time.time() + 60
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        if _visible(page, GB_NUMBER_SEL) is None:
            otp = _visible(page, OTP_SEL + ", input[type='tel'], input[inputmode='numeric']")
            if otp is not None and page.get_by_text(re.compile(r"\bcode\b", re.I)).locator("visible=true").count():
                if ask_code is None:
                    raise DownloadError("The portal asked for a verification code; run `gb download` from a terminal "
                                        "once to enter it.")
                otp.fill(ask_code().strip())
                _click_submit(page, near=otp)
                continue
            try:
                page.wait_for_load_state("networkidle", timeout=20_000)
            except Exception:
                pass
            page.wait_for_timeout(1000)
            log("Signed in.")
            return
        for sel in (".validation-message", ".invalid-feedback", "[role='alert']", ".alert", "[class*='error' i]",
                    "[class*='danger' i]", ".text-danger"):
            texts = [t.strip() for t in page.locator(sel).locator("visible=true").all_inner_texts() if t.strip()]
            if texts:
                raise DownloadError("The Green Button portal rejected the sign-in: " + " / ".join(texts)[:300])
    raise DownloadError("Sign-in to the Green Button portal didn't complete within 60 seconds.")


def _controls_summary(page) -> str:
    """Plain-text list of the visible controls on the page, for writing download steps."""
    js = """() => [...document.querySelectorAll('a,button,input,select,label,h1,h2,h3,h4,[role=tab],[role=button]')]
      .filter(e => e.offsetParent !== null)
      .map(e => {
        const t = (e.innerText || e.value || e.placeholder || e.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 70);
        let extra = '';
        if (e.tagName === 'SELECT') extra = ' options=[' + [...e.options].map(o => o.text.trim()).join(' | ').slice(0, 200) + ']';
        if (e.tagName === 'INPUT') extra = ' type=' + e.type + (e.name ? ' name=' + e.name : '');
        return e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + extra + (t ? '  "' + t + '"' : '');
      })"""
    return "\n".join(page.evaluate(js))


def gbportal_download(profile_dir: Path, out_dir: Path, cfg: dict, *, start: date | None = None,
                      end: date | None = None, headless: bool = True, debug_dir: Path | None = None,
                      ask_code=None, inspect: bool = False, log=print,
                      identity: tuple[str, str, str] | None = None) -> list[Path] | None:
    """Sign in to the Alectra Green Button portal with account details and download data.

    inspect=True signs in, then saves a screenshot, the HTML and a list of controls of the
    page you land on, and stops (no download). Use it to adjust [gbportal] steps.
    """
    url = cfg.get("url", DEFAULT_GB_PORTAL_URL)
    today = date.today()
    end = min(end or today, today)
    start = start or end - timedelta(days=60)
    # The portal's date picker only accepts the last two years (earliest = today minus
    # 2 years plus 1 day, measured 2026-12-05) and nothing after today.
    try:
        earliest = today.replace(year=today.year - 2) + timedelta(days=1)
    except ValueError:  # Feb 29
        earliest = today.replace(year=today.year - 2, day=28) + timedelta(days=1)
    if start < earliest:
        log(f"The portal only keeps data from {earliest}; starting there instead of {start}.")
        start = earliest
    out_dir.mkdir(parents=True, exist_ok=True)
    debug_dir = debug_dir or out_dir.parent / "debug"
    # identity = (name, number, phone) given explicitly (another user's saved details): used as-is,
    # never overridden by the ALECTRA_* environment variables meant for the owner.
    name, number, phone = (identity[0].strip(), _digits(identity[1]), _digits(identity[2])) if identity else _gb_identity(cfg)
    with _playwright()() as p:
        ctx, page = _launch(p, profile_dir, headless=headless)
        try:
            log(f"Opening {url}")
            page.goto(url, wait_until="networkidle", timeout=90_000)
            page.wait_for_timeout(1500)  # Blazor connects and renders after load
            if _visible(page, GB_NUMBER_SEL) is not None:
                _gb_sign_in(page, name, number, phone, ask_code=ask_code, log=log)
            if inspect:
                debug_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(debug_dir, 0o700)

                def record(tag: str) -> None:
                    stamp = f"{datetime.now():%Y%m%d-%H%M%S}-{tag}"
                    page.screenshot(path=str(debug_dir / f"{stamp}.png"), full_page=True)
                    (debug_dir / f"{stamp}.html").write_text(page.content())
                    summary = f"URL: {page.url}\nTITLE: {page.title()}\n\n{_controls_summary(page)}\n"
                    (debug_dir / f"{stamp}-controls.txt").write_text(summary)
                    log(f"--- {tag} ---\n{summary}")
                    log(f"Saved {debug_dir}/{stamp}.png, .html and -controls.txt (they contain your account details; keep them private).\n")

                record("gbportal-landing")
                link = _visible(page, "a[href*='DownloadMyData' i]")
                if link is not None:
                    link.click()
                    page.wait_for_load_state("networkidle", timeout=60_000)
                    page.wait_for_timeout(2500)  # Blazor renders the form after navigation
                    record("gbportal-download")
                return None
            # Long ranges are fetched in pieces in the same session: the first piece runs all
            # steps; later ones start again from the first "fill" (we're still on the form).
            steps = cfg.get("steps") or DEFAULT_GB_STEPS
            first_fill = next((i for i, st in enumerate(steps) if st["action"] == "fill"), 0)
            chunk = max(1, int(cfg.get("chunk_days", 92)))
            files: list[Path] = []
            # The portal's "To" date is exclusive and its days are UTC days, so each piece
            # ends where the next begins; nothing falls between pieces.
            a = start
            while True:
                b = min(end, a + timedelta(days=chunk))
                log(f"Requesting {a} to {b}")
                if files:
                    # Moving forward in time: set the end date before the start date, because
                    # the start picker won't accept a date after the current end date.
                    later = list(steps[first_fill:])
                    fills = [i for i, st in enumerate(later) if st["action"] == "fill"]
                    for i, j in zip(fills, reversed(fills)):
                        if i < j:
                            later[i], later[j] = later[j], later[i]
                    files.append(_run_steps(page, later, a, b, out_dir, log))
                else:
                    files.append(_run_steps(page, steps, a, b, out_dir, log))
                if b >= end:
                    break
                a = b
            return files
        except Exception:
            _save_debug(page, debug_dir, "gbportal", log)
            raise
        finally:
            ctx.close()


# ============================================================== Connect My Data (OAuth / ESPI REST)

class ConnectClient:
    """Minimal Green Button Connect My Data client (NAESB ESPI REST + OAuth 2.0).

    config keys (section [connect]): client_id, client_secret, authorization_endpoint,
    token_endpoint, resource_server (e.g. https://.../DataCustodian/espi/1_1/resource),
    scope, redirect_uri (default http://localhost:8765/callback).
    """

    def __init__(self, cfg: dict, token_file: Path):
        missing = [k for k in ("client_id", "client_secret", "authorization_endpoint", "token_endpoint",
                               "resource_server") if not cfg.get(k)]
        if missing:
            raise DownloadError(f"[connect] is missing {', '.join(missing)} in config.toml. These come from "
                                "Alectra when you register as a Green Button Connect third party.")
        self.cfg = cfg
        self.token_file = token_file
        self.redirect_uri = cfg.get("redirect_uri", "http://localhost:8765/callback")

    # ---- token storage
    def _load(self) -> dict:
        return json.loads(self.token_file.read_text()) if self.token_file.exists() else {}

    def _save(self, tok: dict) -> None:
        tok["obtained_at"] = int(time.time())
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(json.dumps(tok, indent=2))
        os.chmod(self.token_file, 0o600)

    def _token_request(self, data: dict) -> dict:
        import requests
        basic = base64.b64encode(f"{self.cfg['client_id']}:{self.cfg['client_secret']}".encode()).decode()
        r = requests.post(self.cfg["token_endpoint"], data=data, timeout=60,
                          headers={"Authorization": f"Basic {basic}", "Accept": "application/json"})
        if r.status_code >= 400:
            raise DownloadError(f"token request failed: {r.status_code} {r.text[:300]}")
        return r.json()

    # ---- authorisation code flow
    def authorize(self) -> None:
        state = secrets.token_urlsafe(16)
        params = {"response_type": "code", "client_id": self.cfg["client_id"], "redirect_uri": self.redirect_uri,
                  "scope": self.cfg.get("scope", ""), "state": state}
        url = self.cfg["authorization_endpoint"] + "?" + urllib.parse.urlencode(params)
        result: dict = {}
        parsed = urllib.parse.urlparse(self.redirect_uri)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
                result.update(q)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Authorisation received. You can close this tab.")

            def log_message(self, *args):
                pass

        server = HTTPServer((parsed.hostname or "localhost", parsed.port or 80), Handler)
        threading.Thread(target=server.handle_request, daemon=True).start()
        print("Opening the Alectra authorisation page. If it doesn't open, visit:\n" + url)
        webbrowser.open(url)
        for _ in range(600):
            if result:
                break
            time.sleep(0.5)
        server.server_close()
        if result.get("state") != state or "code" not in result:
            raise DownloadError(f"authorisation failed or timed out: {result}")
        tok = self._token_request({"grant_type": "authorization_code", "code": result["code"],
                                   "redirect_uri": self.redirect_uri})
        self._save(tok)
        print("Authorised. Token saved to", self.token_file)

    def access_token(self) -> str:
        tok = self._load()
        if not tok:
            raise DownloadError("not authorised yet; run `gb connect-auth` first")
        expires = tok.get("obtained_at", 0) + int(tok.get("expires_in", 0)) - 60
        if time.time() >= expires and tok.get("refresh_token"):
            new = self._token_request({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
            new.setdefault("refresh_token", tok["refresh_token"])
            for k in ("resourceURI", "authorizationURI"):
                new.setdefault(k, tok.get(k))
            self._save(new)
            tok = new
        return tok["access_token"]

    def fetch(self, out_dir: Path, start: date | None = None, end: date | None = None, log=print) -> Path:
        import requests
        tok = self._load()
        token = self.access_token()
        tok = self._load()
        # The token response's resourceURI points at the customer's Subscription (or UsagePoint).
        resource = tok.get("resourceURI") or self.cfg.get("subscription_uri")
        if not resource:
            raise DownloadError("token response had no resourceURI; set connect.subscription_uri")
        sub_id = resource.rstrip("/").split("/")[-1]
        url = resource if "/Batch/" in resource else f"{self.cfg['resource_server'].rstrip('/')}/Batch/Subscription/{sub_id}"
        params = {}
        if start:
            params["published-min"] = datetime.combine(start, datetime.min.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if end:
            params["published-max"] = datetime.combine(end, datetime.min.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        log(f"GET {url}")
        r = requests.get(url, params=params, timeout=300,
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/atom+xml"})
        if r.status_code >= 400:
            raise DownloadError(f"data request failed: {r.status_code} {r.text[:300]}")
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}-connect.xml"
        target.write_bytes(r.content)
        log(f"Saved {target}")
        return target
