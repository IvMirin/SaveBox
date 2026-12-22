"""Builds the static page from web/ into site/: one page per language, a sitemap and an installable-app manifest.
No server is needed; .github/workflows/pages.yml publishes it for free on GitHub Pages.

    BOT_USERNAME=YourBot SITE_URL=https://<user>.github.io/SaveBox/ python scripts/build_web.py
"""
import html
import json
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RTL = {"ar"}


def build(bot: str, site: str, out: Path, api: bool = False) -> list:
    """api=True: the page of savebox/web.py, which downloads by itself. Otherwise it only opens the bot."""
    if not re.fullmatch(r"[A-Za-z]\w{4,31}", bot):
        raise ValueError("BOT_USERNAME must be the bot's username without @")
    if not re.fullmatch(r"https?://[\w.:-]+(/[\w./-]*)?", site):
        raise ValueError("SITE_URL must be the address of the page, for example https://name.github.io/SaveBox/")
    site = site.rstrip("/") + "/"
    web = ROOT / "web"
    texts = json.loads((web / "strings.json").read_text(encoding="utf-8"))
    template = (web / "page.html").read_text(encoding="utf-8")
    for mark, keep in (("#", api), ("^", not api)):  # {{#api}}...{{/api}} and {{^api}}...{{/api}}
        template = re.sub(r"\{\{%s\}\}(.*?)\{\{/api\}\}" % re.escape(mark + "api"),
                          lambda m: m.group(1) if keep else "", template, flags=re.DOTALL)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    for name in ("app.js", "link.js", *["download.js"] * api, "style.css", "logo.svg", "logo-dark.svg", "icon.svg", "icon-192.png",
                 "icon-512.png", "og.png"):
        shutil.copy(web / name, out / name)
    shutil.copytree(web / "fonts", out / "fonts")
    address = lambda lang: site if lang == "en" else f"{site}{lang}/"  # noqa: E731
    alternates = "\n".join(f'<link rel="alternate" hreflang="{c}" href="{address(c)}">' for c in texts)
    alternates += f'\n<link rel="alternate" hreflang="x-default" href="{site}">'
    for lang, strings in texts.items():
        root = "" if lang == "en" else "../"
        options = "".join(
            f'<option value="{root}{"" if c == "en" else c + "/"}{"./" if c == "en" and not root else ""}"'
            f'{" selected" if c == lang else ""}>{html.escape(texts[c]["name"])}</option>' for c in texts)
        values = {k: html.escape(v) for k, v in strings.items()}
        values.update(lang=lang, dir="rtl" if lang in RTL else "ltr", bot=bot, site=site, root=root,
                      canonical=address(lang), alternates=alternates, languages=options)
        page = re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template)
        folder = out if lang == "en" else out / lang
        folder.mkdir(exist_ok=True)
        (folder / "index.html").write_text(page, encoding="utf-8")
    manifest = {
        "name": "SaveBox", "short_name": "SaveBox", "start_url": "./", "scope": "./", "display": "standalone",
        "background_color": "#efe4ff", "theme_color": "#efe4ff",
        "icons": [{"src": f"icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": p}
                  for n in (192, 512) for p in ("any", "maskable")],
        # puts SaveBox into the Android "Share" menu of every app
        "share_target": {"action": "./", "method": "GET", "params": {"title": "title", "text": "text", "url": "url"}},
    }
    (out / "manifest.webmanifest").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    urls = "".join(f"<url><loc>{address(c)}</loc></url>" for c in texts)
    (out / "sitemap.xml").write_text(
        f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
        encoding="utf-8")
    (out / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {site}sitemap.xml\n")
    return list(texts)


if __name__ == "__main__":
    try:
        done = build(os.getenv("BOT_USERNAME", "").strip().lstrip("@"), os.getenv("SITE_URL", "").strip(), ROOT / "site")
    except ValueError as e:
        sys.exit(str(e))
    print(f"site/: {len(done)} languages: {', '.join(done)}")
