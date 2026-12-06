"""Write the web app: a folder for nginx (web/) and a single-file standalone report.

Both use the same app (greenbutton/webapp/). The folder version loads
data.json. The standalone version has the CSS, JS and data inlined so it can
be opened from disk or emailed.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

APP_DIR = Path(__file__).with_name("webapp")
STATIC = ("index.html", "app.css", "app.js")


def _json(data: dict) -> str:
    return json.dumps(data, separators=(",", ":"))


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)  # nginx never serves a half-written file


def write_site(payload: dict, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o755)
    for name in STATIC:
        _atomic_write(out / name, (APP_DIR / name).read_text(encoding="utf-8"))
    _atomic_write(out / "data.json", _json(payload))
    return out


def render_standalone(payload: dict, out: str | Path) -> Path:
    html = (APP_DIR / "index.html").read_text(encoding="utf-8")
    css = (APP_DIR / "app.css").read_text(encoding="utf-8")
    js = (APP_DIR / "app.js").read_text(encoding="utf-8")
    data = _json(payload).replace("</", "<\\/")
    js = js.replace("</script", "<\\/script")
    html = html.replace('<link rel="stylesheet" href="app.css">', f"<style>\n{css}\n</style>")
    html = html.replace('<script src="app.js"></script>',
                        f"<script>window.GB_DATA = {data};</script>\n<script>\n{js}\n</script>")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


__all__ = ["write_site", "render_standalone", "shutil"]
