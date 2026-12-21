"""The tight recipe format: fixed fields, hard limits, no links."""
import re
import unicodedata

TAGS = ["breakfast", "lunch", "dinner", "side", "dessert", "snack", "drink", "high protein",
        "vegetarian", "vegan", "gluten free", "quick", "slow cooker", "grill", "meal prep"]
LIMITS = {"name": 80, "description": 160, "ingredient": 120, "step": 400, "note": 200}
LONGEST = 20_000   # characters in a whole form; the limits below allow about 14,000
MAX = {"ingredients": 40, "steps": 20, "notes": 3, "tags": 4}
# One character before the dot is enough to find a name.com; matching the whole name was quadratic and let one
# long line of "a-a-a-" hold up the site for minutes.
LINK = re.compile(r"https?://|www\.|[a-z0-9-]\.(com|net|org|io|co|ly|me|info|biz|xyz|shop|site|link)\b", re.IGNORECASE)
RESERVED = {"login", "logout", "me", "new", "admin", "static", "healthz", "sitemap.xml", "robots.txt", "favicon.svg", "about", "privacy", "api", "mcp", "auth", "feed.xml", "llms.txt"}


def lines(text: str) -> list[str]:
    out = []
    for ln in (text or "").splitlines():
        ln = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", ln).strip()
        ln = re.sub(r"\s+", " ", ln)
        if ln:
            out.append(ln)
    return out


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def validate(form: dict) -> tuple[dict, list[str]]:
    err = []
    if sum(len(str(v or "")) for v in form.values()) > LONGEST:
        return {}, ["That is too long for a recipe."]
    r = {
        "name": clean(form.get("name")),
        "description": clean(form.get("description")),
        "ingredients": lines(form.get("ingredients")),
        "steps": lines(form.get("steps")),
        "notes": lines(form.get("notes")),
        "tags": [t for t in TAGS if t in (form.get("tags") or [])],
    }
    try:
        r["servings"] = int(form.get("servings") or 0)
    except ValueError:
        r["servings"] = 0
    m = (form.get("minutes") or "").strip()
    try:
        r["minutes"] = int(m) if m else None
    except ValueError:
        r["minutes"] = -1
    if not 3 <= len(r["name"]) <= LIMITS["name"]:
        err.append(f"Name: 3 to {LIMITS['name']} characters.")
    if not 10 <= len(r["description"]) <= LIMITS["description"]:
        err.append(f"Description: one line, 10 to {LIMITS['description']} characters.")
    if not 1 <= r["servings"] <= 24:
        err.append("Servings: a number from 1 to 24.")
    if r["minutes"] is not None and not 1 <= r["minutes"] <= 1440:
        err.append("Total time: minutes from 1 to 1440, or leave it blank.")
    for key, lim, lo in (("ingredients", "ingredient", 2), ("steps", "step", 1), ("notes", "note", 0)):
        items = r[key]
        if not lo <= len(items) <= MAX[key]:
            err.append(f"{key.title()}: {lo} to {MAX[key]} lines.")
        if any(len(x) > LIMITS[lim] for x in items):
            err.append(f"{key.title()}: each line {LIMITS[lim]} characters or fewer.")
    if len(r["tags"]) > MAX["tags"]:
        err.append(f"Tags: pick up to {MAX['tags']}.")
    text = " ".join([r["name"], r["description"], *r["ingredients"], *r["steps"], *r["notes"]])
    if LINK.search(text):
        err.append("No links or web addresses, anywhere.")
    return r, err


def slugify(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60].strip("-")
    return s or "recipe"
