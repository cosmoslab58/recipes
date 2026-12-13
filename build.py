"""Build the static recipes site: recipes/*.yaml -> site/ (HTML, sitemap, robots)."""
import datetime as dt
import json
import re
import shutil
import sys
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

HERE = Path(__file__).parent
BASE = "https://recipes.cosmoslab.dev"
REQUIRED = ("name", "description", "added", "servings", "ingredients", "steps")


def slug(path: Path) -> str:
    s = path.stem
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", s):
        sys.exit(f"{path.name}: file name must be lowercase-words-with-dashes")
    return s


def load() -> list[dict]:
    out = []
    for p in sorted((HERE / "recipes").glob("*.yaml")):
        r = yaml.safe_load(p.read_text())
        missing = [k for k in REQUIRED if not r.get(k)]
        if missing:
            sys.exit(f"{p.name}: missing {', '.join(missing)}")
        for s in r["steps"]:
            if not (isinstance(s, dict) and s.get("text")):
                sys.exit(f"{p.name}: every step needs text")
        r["slug"] = slug(p)
        r["url"] = f"{BASE}/{r['slug']}/"
        r.setdefault("tags", [])
        r.setdefault("notes", [])
        r["search"] = " ".join([r["name"], r.get("category", ""), r.get("cuisine", ""), *r["tags"], *r["ingredients"]]).lower()
        out.append(r)
    out.sort(key=lambda r: (str(r["added"]), r["name"]), reverse=True)
    return out


def jsonld(r: dict) -> str:
    d = {
        "@context": "https://schema.org", "@type": "Recipe",
        "name": r["name"], "description": r["description"].strip(),
        "author": {"@type": "Organization", "name": "cosmoslab"},
        "datePublished": str(r["added"]), "recipeYield": f"{r['servings']} servings",
        "recipeIngredient": r["ingredients"],
        "recipeInstructions": [{"@type": "HowToStep", "name": s.get("title", ""), "text": s["text"],
                                "url": f"{r['url']}#step-{i}"} for i, s in enumerate(r["steps"], 1)],
        "keywords": ", ".join(r["tags"]), "url": r["url"],
    }
    if r.get("category"):
        d["recipeCategory"] = r["category"]
    if r.get("cuisine"):
        d["recipeCuisine"] = r["cuisine"]
    return json.dumps(d, ensure_ascii=False, indent=1).replace("</", "<\\/")


def build(out: Path) -> list[dict]:
    recipes = load()
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape())
    env.globals.update(base=BASE, year=dt.date.today().year)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(HERE / "static", out)
    (out / "index.html").write_text(env.get_template("index.html").render(recipes=recipes))
    for r in recipes:
        d = out / r["slug"]
        d.mkdir()
        (d / "index.html").write_text(env.get_template("recipe.html").render(r=r, jsonld=jsonld(r)))
    urls = [(f"{BASE}/", max((str(r["added"]) for r in recipes), default=None))]
    urls += [(r["url"], str(r["added"])) for r in recipes]
    sm = "".join(f"<url><loc>{u}</loc>" + (f"<lastmod>{m}</lastmod>" if m else "") + "</url>" for u, m in urls)
    (out / "sitemap.xml").write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{sm}</urlset>\n')
    (out / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {BASE}/sitemap.xml\n")
    return recipes


if __name__ == "__main__":
    rs = build(HERE / (sys.argv[1] if len(sys.argv) > 1 else "site"))
    print(f"built {len(rs)} recipe(s)")
