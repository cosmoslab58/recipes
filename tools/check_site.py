"""Checks the built site: local links resolve, each recipe has valid Recipe JSON-LD, sitemap lists every page."""
import json
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
bad = []
pages = list(root.rglob("*.html"))
for p in pages:
    h = p.read_text()
    for link in re.findall(r'(?:href|src)="(/[^"#]*)', h):
        t = root / link.lstrip("/")
        if not (t.is_file() or (t / "index.html").is_file()):
            bad.append(f"{p}: broken link {link}")
    if p.parent != root:
        m = re.search(r'<script type="application/ld\+json">(.*?)</script>', h, re.S)
        if not m:
            bad.append(f"{p}: no JSON-LD")
            continue
        d = json.loads(m.group(1))
        for k in ("name", "recipeIngredient", "recipeInstructions"):
            if not d.get(k):
                bad.append(f"{p}: JSON-LD missing {k}")
sm = (root / "sitemap.xml").read_text()
for p in pages:
    rel = "" if p.parent == root else p.parent.name + "/"
    if f"https://recipes.cosmoslab.dev/{rel}<" not in sm:
        bad.append(f"sitemap missing {rel or '/'}")
print("\n".join(bad) or f"ok: {len(pages)} pages")
sys.exit(1 if bad else 0)
