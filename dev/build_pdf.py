#!/usr/bin/env python3
"""Render README.md to docs/PiellyBox-README.pdf.

Markdown -> HTML (python-markdown) -> PDF (headless Chromium/Chrome).
The PDF is a build artifact of the README: never edit it by hand, re-run this.

    dev/dev.sh pdf                      # usual way
    python dev/build_pdf.py [--paper A4] [--html-only] [SRC.md] [OUT.pdf]

Needs: `pip install markdown` and any Chromium/Chrome binary
(system one, a Playwright download, or $CHROME).
"""
from __future__ import annotations

import argparse
import glob
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CSS = """
@page { size: %(paper)s; margin: 16mm 15mm 18mm; }
* { box-sizing: border-box; }
html { font-size: 10.5pt; }
body {
  font-family: -apple-system, "Segoe UI", "Noto Sans", "DejaVu Sans", Helvetica, Arial, sans-serif;
  line-height: 1.5; color: #1f2328; margin: 0;
}
h1, h2, h3, h4 { line-height: 1.25; margin: 1.4em 0 .6em; break-after: avoid; }
h1 { font-size: 2em; margin-top: 0; padding-bottom: .3em; border-bottom: 1px solid #d1d9e0; }
h2 { font-size: 1.45em; padding-bottom: .3em; border-bottom: 1px solid #d1d9e0; }
h3 { font-size: 1.2em; }
p, ul, ol, pre, table, blockquote { margin: 0 0 .9em; }
p { orphans: 3; widows: 3; }
ul, ol { padding-left: 1.8em; }
li + li { margin-top: .2em; }
a { color: #0969da; text-decoration: none; }
code, pre {
  font-family: "SFMono-Regular", Consolas, "DejaVu Sans Mono", "Liberation Mono", monospace;
  font-size: .86em;
}
code { background: #eff1f3; padding: .15em .35em; border-radius: 4px; }
pre {
  background: #f6f8fa; padding: .9em 1em; border-radius: 6px; line-height: 1.4;
  white-space: pre-wrap; overflow-wrap: anywhere; break-inside: avoid;
}
pre code { background: none; padding: 0; font-size: 1em; }
img {
  display: block; width: auto; max-width: 100%%; max-height: 105mm; margin: .4em auto 1em;
  border: 1px solid #d1d9e0; border-radius: 4px;
}
/* a caption paragraph stays with the screenshot that follows it */
p:has(+ p > img:only-child) { break-after: avoid; break-inside: avoid; }
p:has(> img:only-child) { break-inside: avoid; }
table { border-collapse: collapse; width: 100%%; break-inside: avoid; }
th, td { border: 1px solid #d1d9e0; padding: .35em .7em; text-align: left; vertical-align: top; }
th { background: #f6f8fa; }
blockquote { margin-left: 0; padding: 0 1em; color: #59636e; border-left: .25em solid #d1d9e0; }
hr { border: 0; border-top: 1px solid #d1d9e0; margin: 1.5em 0; }
"""


def find_chrome() -> str:
    env = os.environ.get("CHROME")
    if env:
        return env
    # Prefer the headless shell: on some hosts (WSL) the full browser prints
    # nothing and never exits.
    cache = Path.home() / ".cache/ms-playwright"
    for pattern in (
        "chromium_headless_shell-*/chrome-*/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-*/headless_shell",
        "chromium-*/chrome-linux*/chrome",
    ):
        hits = sorted(
            glob.glob(str(cache / pattern)),
            key=lambda p: int(re.search(r"-(\d+)/", p).group(1)),
        )
        if hits:
            break
    if hits:
        return hits[-1]
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"):
        path = shutil.which(name)
        if path:
            return path
    sys.exit("no Chromium/Chrome found — install one, or set CHROME=/path/to/binary")


def render_html(src: Path, paper: str) -> str:
    try:
        import markdown
    except ImportError:
        sys.exit(f"python 'markdown' package missing: {sys.executable} -m pip install markdown")
    text = src.read_text(encoding="utf-8")
    body = markdown.markdown(text, extensions=["extra", "sane_lists", "toc"], output_format="html5")
    body = localize(body, src.parent.resolve())
    m = re.search(r"^#\s+(.+)$", text, re.M)
    title = m.group(1).strip() if m else src.stem
    return (
        "<!doctype html>\n<html lang=en><head><meta charset=utf-8>"
        f"<title>{html.escape(title)}</title>"
        f"<style>{CSS % {'paper': paper}}</style></head>\n<body>\n{body}\n</body></html>\n"
    )


def localize(body: str, base: Path) -> str:
    """Make the HTML self-contained for printing.

    Images become absolute file URLs (they get embedded in the PDF). Links to
    other repo files are unwrapped to plain text: as links they would bake this
    machine's file paths into the PDF. Web links and #anchors are kept.
    """
    def img(m: re.Match) -> str:
        src = m.group(2)
        if re.match(r"[a-z]+:", src):
            return m.group(0)
        return f"{m.group(1)}{(base / src).as_uri()}{m.group(3)}"

    body = re.sub(r'(<img[^>]*\ssrc=")([^"]+)(")', img, body)
    return re.sub(r'<a href="(?![a-z]+:|#)[^"]*">(.*?)</a>', r"\1", body, flags=re.S)


def missing_images(page: str) -> list[str]:
    srcs = re.findall(r'<img[^>]*\ssrc="file://([^"]+)"', page)
    return [s for s in srcs if not Path(urllib.parse.unquote(s)).is_file()]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("src", nargs="?", default=str(ROOT / "README.md"))
    ap.add_argument("out", nargs="?", default=str(ROOT / "docs/PiellyBox-README.pdf"))
    ap.add_argument("--paper", default="Letter", help="CSS page size: Letter (default), A4, ...")
    ap.add_argument("--html-only", action="store_true", help="write OUT as .html and skip Chromium")
    args = ap.parse_args()

    src, out = Path(args.src).resolve(), Path(args.out).resolve()
    page = render_html(src, args.paper)
    gone = missing_images(page)
    if gone:
        sys.exit("missing images referenced by %s: %s" % (src.name, ", ".join(gone)))

    out.parent.mkdir(parents=True, exist_ok=True)
    if args.html_only:
        out = out.with_suffix(".html")
        out.write_text(page, encoding="utf-8")
        print(f">> {out}")
        return

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        page_file = Path(tmp) / "page.html"
        page_file.write_text(page, encoding="utf-8")
        tmp_pdf = Path(tmp) / "out.pdf"
        cmd = [
            find_chrome(), "--headless", "--disable-gpu", "--no-sandbox",
            "--no-pdf-header-footer", f"--user-data-dir={tmp}/profile",
            f"--print-to-pdf={tmp_pdf}", page_file.as_uri(),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            err = f"exit {res.returncode}:\n{res.stderr[-2000:]}" if res.returncode else ""
        except subprocess.TimeoutExpired:
            err = "no exit after 60 s"
        if not tmp_pdf.is_file() or tmp_pdf.stat().st_size == 0:
            sys.exit(f"{cmd[0]} produced no PDF ({err or 'no error reported'}).\n"
                     "Try another browser binary: CHROME=/path/to/chrome-headless-shell")
        shutil.move(str(tmp_pdf), out)
    print(f">> {out} ({out.stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    main()
