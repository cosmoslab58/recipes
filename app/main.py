"""cosmoslab recipes: a public, no-nonsense recipe site. Anyone signed in by an emailed link can post
recipes in a fixed format and upvote; the most-voted recipes rise to the top."""
import asyncio
import base64
import datetime as dt
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import yaml
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import mail
from .db import DB
from .recipe import LIMITS, MAX, RESERVED, TAGS, slugify, validate

HERE = Path(__file__).parent
log = logging.getLogger("recipes")
SESSION_DAYS = 90
LINK_MINUTES = 20
HIDE_AT_REPORTS = 3
REASONS = {"spam": "Spam or advertising", "offensive": "Offensive", "copied": "Copied from somewhere else",
           "not-recipe": "Not a recipe"}


def turnstile_ok(secret: str, token: str, remote_ip: str) -> bool:
    """Ask Cloudflare whether the Turnstile token from the form is genuine (fails closed)."""
    if not token:
        return False
    body = urllib.parse.urlencode({"secret": secret, "response": token, "remoteip": remote_ip}).encode()
    try:
        with urllib.request.urlopen("https://challenges.cloudflare.com/turnstile/v0/siteverify", data=body, timeout=10) as r:
            return bool(json.load(r).get("success"))
    except (OSError, ValueError) as ex:
        log.warning("turnstile check failed: %s", ex)
        return False


def h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_app(env: dict | None = None) -> FastAPI:
    e = {**os.environ, **(env or {})}
    base = e.get("BASE_URL", "https://recipes.cosmoslab.dev").rstrip("/")
    owners = {x.strip().lower() for x in e.get("OWNER_EMAILS", "").split(",") if x.strip()}
    mail_host, mail_port = e.get("MAIL_HOST", ""), int(e.get("MAIL_PORT", "25"))
    sender = e.get("MAIL_FROM", "cosmoslab recipes <service@cosmoslab.dev>")
    indexnow_key = e.get("INDEXNOW_KEY", "")
    g_id, g_secret = e.get("GOOGLE_CLIENT_ID", ""), e.get("GOOGLE_CLIENT_SECRET", "")
    ts_key, ts_secret = e.get("TURNSTILE_SITEKEY", ""), e.get("TURNSTILE_SECRET", "")
    google_token_url = e.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
    secure = base.startswith("https://")
    db = DB(Path(e.get("DATA_DIR", "data")) / "recipes.db")

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.globals.update(google=bool(g_id and g_secret), turnstile=ts_key if ts_secret else "", base=base, tags_all=TAGS, limits=LIMITS, maxes=MAX, reasons=REASONS,
                           year=dt.date.today().year)
    tpl.env.filters["day"] = lambda ts: dt.datetime.fromtimestamp(ts).strftime("%b %-d, %Y")
    tpl.env.filters["iso"] = lambda ts: dt.datetime.fromtimestamp(ts, dt.UTC).date().isoformat()

    def notify(subject: str, body: str) -> None:
        for o in owners:
            threading.Thread(target=mail.send, args=(mail_host, mail_port, sender, o, subject, body), daemon=True).start()

    def ping(urls: list[str]) -> None:
        if not indexnow_key or not secure:
            return
        host = urlparse(base).hostname
        body = json.dumps({"host": host, "key": indexnow_key, "keyLocation": f"{base}/{indexnow_key}.txt",
                           "urlList": urls}).encode()
        def go():
            try:
                urllib.request.urlopen(urllib.request.Request("https://api.indexnow.org/indexnow", data=body,
                                       headers={"Content-Type": "application/json"}), timeout=20)
            except OSError as ex:
                log.warning("indexnow ping failed: %s", ex)
        threading.Thread(target=go, daemon=True).start()

    # ---- seed: recipes/*.yaml in the repo are published once, under the first owner's account
    def seed() -> None:
        seed_dir = Path(e.get("SEED_DIR", HERE.parent / "recipes"))
        if not owners or not seed_dir.is_dir():
            return
        owner = min(owners)
        uid = user_for(owner, default_name="cosmoslab")
        for p in sorted(seed_dir.glob("*.yaml")):
            if db.one("SELECT 1 FROM recipes WHERE slug=?", p.stem):
                continue
            y = yaml.safe_load(p.read_text())
            steps = [f"{s['title']}: {s['text']}" if s.get("title") else s["text"] for s in y["steps"]]
            ts = time.mktime(dt.date.fromisoformat(str(y["added"])).timetuple()) + 12 * 3600
            db.run("INSERT INTO recipes (slug,user_id,name,description,servings,minutes,ingredients,steps,notes,"
                   "tags,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", p.stem, uid, y["name"],
                   " ".join(y["description"].split()), y["servings"], y.get("minutes"),
                   json.dumps(y["ingredients"]), json.dumps(steps), json.dumps(y.get("notes", [])),
                   json.dumps([t for t in TAGS if t in y.get("tags", [])]), ts, ts)

    def user_for(email: str, default_name: str | None = None) -> int:
        r = db.one("SELECT id FROM users WHERE email=?", email)
        if r:
            return r["id"]
        return db.run("INSERT INTO users (email,name,created) VALUES (?,?,?)", email, default_name, time.time())

    seed()

    # ---- helpers
    def me(request: Request):
        tok = request.cookies.get("s")
        if not tok:
            return None
        r = db.one("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.hash=? AND s.expires>?",
                   h(tok), time.time())
        return r if r and not r["banned"] else None

    def is_owner(u) -> bool:
        return bool(u) and u["email"] in owners

    def ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    def same_origin(request: Request) -> bool:
        src = request.headers.get("origin") or request.headers.get("referer") or ""
        return urlparse(src).netloc == urlparse(base).netloc or (not secure and src.startswith("http://testserver"))

    def page(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
        return tpl.TemplateResponse(request, name, {"me": me(request), "is_owner": is_owner(me(request)), **ctx},
                                    status_code=status)

    def load(r) -> dict:
        d = dict(r)
        for k in ("ingredients", "steps", "notes", "tags"):
            d[k] = json.loads(d[k])
        d["url"] = f"{base}/{d['slug']}"
        return d

    def get_recipe(slug: str, request: Request):
        r = db.one("SELECT r.*, u.name AS author FROM recipes r JOIN users u ON u.id=r.user_id WHERE r.slug=? AND r.deleted=0", slug)
        if not r:
            return None
        if r["hidden"] and not is_owner(me(request)):
            return None
        return load(r)

    def bad_request(msg: str = "That request didn't come from this site.") -> PlainTextResponse:
        return PlainTextResponse(msg, status_code=403)

    def to_login(request: Request) -> RedirectResponse:
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp: Response = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self'; style-src 'self'; "
                                "script-src 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; "
                                "form-action 'self' https://accounts.google.com; frame-ancestors 'none'; base-uri 'self'")
        return resp

    # ---- public pages
    @app.get("/healthz")
    def healthz():
        db.one("SELECT 1")
        return PlainTextResponse("ok")

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, sort: str = "top", q: str = "", tag: str = "", page_no: int = 1):
        sort = "new" if sort == "new" else "top"
        where, args = ["r.deleted=0", "r.hidden=0"], []
        for w in q.lower().split()[:6]:
            where.append("(lower(r.name) LIKE ? OR lower(r.description) LIKE ? OR lower(r.ingredients) LIKE ?)")
            args += [f"%{w}%"] * 3
        if tag in TAGS:
            where.append("r.tags LIKE ?")
            args.append(f'%"{tag}"%')
        order = "r.created DESC" if sort == "new" else "r.votes DESC, r.created DESC"
        page_no = max(1, page_no)
        rows = db.q(f"SELECT r.*, u.name AS author FROM recipes r JOIN users u ON u.id=r.user_id "
                    f"WHERE {' AND '.join(where)} ORDER BY {order} LIMIT 51 OFFSET ?", *args, (page_no - 1) * 50)
        mine = set()
        u = me(request)
        if u:
            mine = {r["recipe_id"] for r in db.q("SELECT recipe_id FROM votes WHERE user_id=?", u["id"])}
        return page(request, "index.html", recipes=[load(r) for r in rows[:50]], more=len(rows) > 50,
                    sort=sort, q=q, tag=tag if tag in TAGS else "", page_no=page_no, voted=mine)

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots():
        return ("User-agent: *\nAllow: /\nDisallow: /login\nDisallow: /me\nDisallow: /new\nDisallow: /admin\n"
                "Disallow: /*/edit\nDisallow: /*?\n"
                f"Sitemap: {base}/sitemap.xml\n")

    @app.get("/sitemap.xml")
    def sitemap():
        rows = db.q("SELECT slug, updated FROM recipes WHERE deleted=0 AND hidden=0 ORDER BY created DESC LIMIT 45000")
        last = max((r["updated"] for r in rows), default=time.time())
        def iso(ts): return dt.datetime.fromtimestamp(ts, dt.UTC).date().isoformat()
        items = [f"<url><loc>{base}/</loc><lastmod>{iso(last)}</lastmod></url>"]
        items += [f"<url><loc>{base}/{r['slug']}</loc><lastmod>{iso(r['updated'])}</lastmod></url>" for r in rows]
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               + "".join(items) + "</urlset>\n")
        return Response(xml, media_type="application/xml")

    if indexnow_key:
        @app.get(f"/{indexnow_key}.txt", response_class=PlainTextResponse)
        def indexnow_keyfile():
            return indexnow_key

    @app.get("/favicon.svg")
    def favicon():
        return Response((HERE / "static" / "favicon.svg").read_bytes(), media_type="image/svg+xml")

    # ---- sign in by emailed link
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        return page(request, "login.html", next=next if next.startswith("/") and not next.startswith("//") else "/")

    @app.post("/login", response_class=HTMLResponse)
    async def login_send(request: Request, email: str = Form(""), next: str = Form("/"), website: str = Form("")):
        if not same_origin(request):
            return bad_request()
        email = email.strip().lower()
        nxt = next if next.startswith("/") and not next.startswith("//") else "/"
        if website or "@" not in email or len(email) > 200 or " " in email:
            return page(request, "login.html", 400, next=nxt, error="Enter a valid email address.")
        if ts_secret:
            f = await request.form()
            if not await asyncio.to_thread(turnstile_ok, ts_secret, str(f.get("cf-turnstile-response", "")), ip(request)):
                return page(request, "login.html", 400, next=nxt, error="The robot check didn't pass. Try again.")
        if db.allow("login-email", email, 3, 3600) and db.allow("login-ip", ip(request), 10, 3600):
            tok = secrets.token_urlsafe(32)
            db.run("INSERT INTO login_links VALUES (?,?,?,0)", h(tok), email, time.time() + LINK_MINUTES * 60)
            link = f"{base}/login/{tok}?next={nxt}"
            threading.Thread(target=mail.send, daemon=True, args=(
                mail_host, mail_port, sender, email, "Your sign-in link for cosmoslab recipes",
                (f"Open this link to sign in to cosmoslab recipes:\n\n{link}\n\n"
                 f"It works once, for {LINK_MINUTES} minutes. If you didn't ask for it, ignore this email.\n"))).start()
        return page(request, "login.html", next=nxt, sent=email)

    @app.get("/login/{tok}", response_class=HTMLResponse)
    def login_confirm(request: Request, tok: str, next: str = "/"):
        # A button, not an automatic sign-in: mail scanners open links, and must not use them up.
        return page(request, "login_confirm.html", tok=tok, next=next)

    @app.post("/login/{tok}")
    def login_finish(request: Request, tok: str, next: str = Form("/")):
        if not same_origin(request):
            return bad_request()
        r = db.one("SELECT * FROM login_links WHERE hash=?", h(tok))
        if not r or r["used"] or r["expires"] < time.time():
            return page(request, "login.html", 400, next="/", error="That link has expired or was already used. Ask for a new one.")
        db.run("UPDATE login_links SET used=1 WHERE hash=?", h(tok))
        return start_session(r["email"], next)

    def start_session(email: str, next: str) -> Response:
        uid = user_for(email)
        if db.one("SELECT banned FROM users WHERE id=?", uid)["banned"]:
            return PlainTextResponse("This account can't sign in.", status_code=403)
        s = secrets.token_urlsafe(32)
        db.run("INSERT INTO sessions VALUES (?,?,?)", h(s), uid, time.time() + SESSION_DAYS * 86400)
        has_name = db.one("SELECT name FROM users WHERE id=?", uid)["name"]
        nxt = next if next.startswith("/") and not next.startswith("//") else "/"
        resp = RedirectResponse(nxt if has_name else f"/me?next={nxt}", status_code=303)
        resp.set_cookie("s", s, max_age=SESSION_DAYS * 86400, httponly=True, secure=secure, samesite="lax")
        return resp

    # ---- sign in with Google (OpenID Connect, code flow with PKCE; only the email is used)
    @app.get("/auth/google")
    def google_start(request: Request, next: str = "/"):
        if not (g_id and g_secret):
            return page(request, "404.html", 404)
        if not db.allow("google-ip", ip(request), 30, 3600):
            return PlainTextResponse("Too many sign-in attempts. Try again later.", status_code=429)
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        nxt = next if next.startswith("/") and not next.startswith("//") else "/"
        db.run("INSERT INTO login_links VALUES (?,?,?,0)", h("g:" + state), json.dumps({"v": verifier, "next": nxt}),
               time.time() + 600)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = urllib.parse.urlencode({"client_id": g_id, "redirect_uri": f"{base}/auth/google/callback",
                                    "response_type": "code", "scope": "openid email", "state": state,
                                    "code_challenge": challenge, "code_challenge_method": "S256",
                                    "prompt": "select_account"})
        resp = RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{q}", status_code=303)
        resp.set_cookie("gs", state, max_age=600, httponly=True, secure=secure, samesite="lax")
        return resp

    @app.get("/auth/google/callback")
    def google_done(request: Request, state: str = "", code: str = "", error: str = ""):
        fail = page(request, "login.html", 400, next="/", error="Google sign-in didn't finish. Try again.")
        if error or not code or not state or request.cookies.get("gs") != state:
            return fail
        row = db.one("SELECT * FROM login_links WHERE hash=?", h("g:" + state))
        if not row or row["used"] or row["expires"] < time.time():
            return fail
        db.run("UPDATE login_links SET used=1 WHERE hash=?", h("g:" + state))
        st = json.loads(row["email"])
        body = urllib.parse.urlencode({"code": code, "client_id": g_id, "client_secret": g_secret,
                                       "redirect_uri": f"{base}/auth/google/callback",
                                       "grant_type": "authorization_code", "code_verifier": st["v"]}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(google_token_url, data=body), timeout=15) as r:
                tok = json.load(r)
            # The ID token came straight from Google's token endpoint over TLS with our client secret,
            # so its claims are trusted without a signature check (OpenID Connect Core 3.1.3.7).
            payload = tok["id_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (OSError, KeyError, ValueError, IndexError) as ex:
            log.warning("google token exchange failed: %s", ex)
            return fail
        if (claims.get("aud") != g_id or claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com")
                or not claims.get("email_verified") or claims.get("exp", 0) < time.time() or not claims.get("email")):
            return fail
        resp = start_session(claims["email"].strip().lower(), st["next"])
        resp.delete_cookie("gs")
        return resp

    @app.post("/logout")
    def logout(request: Request):
        if not same_origin(request):
            return bad_request()
        if tok := request.cookies.get("s"):
            db.run("DELETE FROM sessions WHERE hash=?", h(tok))
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie("s")
        return resp

    @app.get("/me", response_class=HTMLResponse)
    def me_page(request: Request, next: str = "/"):
        u = me(request)
        if not u:
            return to_login(request)
        mine = [load(r) for r in db.q("SELECT r.*, ? AS author FROM recipes r WHERE user_id=? AND deleted=0 "
                                      "ORDER BY created DESC", u["name"], u["id"])]
        return page(request, "me.html", mine=mine, next=next)

    @app.post("/me", response_class=HTMLResponse)
    def me_save(request: Request, name: str = Form(""), next: str = Form("/")):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        if not u:
            return to_login(request)
        name = " ".join(name.split())
        err = None
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._'-]{1,29}", name):
            err = "Display name: 2 to 30 letters, numbers, spaces, dots, dashes."
        elif db.one("SELECT 1 FROM users WHERE name=? AND id<>?", name, u["id"]):
            err = "That name is taken."
        elif name.lower() in {"cosmoslab", "admin", "moderator"} and not is_owner(u):
            err = "That name is reserved."
        if err:
            mine = []
            return page(request, "me.html", 400, mine=mine, next=next, error=err, name_value=name)
        db.run("UPDATE users SET name=? WHERE id=?", name, u["id"])
        nxt = next if next.startswith("/") and not next.startswith("//") else "/"
        return RedirectResponse(nxt, status_code=303)

    # ---- posting and editing
    def need_name(request: Request):
        u = me(request)
        if not u:
            return None, to_login(request)
        if not u["name"]:
            return None, RedirectResponse(f"/me?next={request.url.path}", status_code=303)
        return u, None

    @app.get("/new", response_class=HTMLResponse)
    def new_form(request: Request):
        _, redirect = need_name(request)
        if redirect:
            return redirect
        return page(request, "edit.html", r={}, form={}, errors=[], action="/new")

    @app.post("/new", response_class=HTMLResponse)
    async def new_save(request: Request):
        if not same_origin(request):
            return bad_request()
        u, redirect = need_name(request)
        if redirect:
            return redirect
        f = await request.form()
        form = {k: f.get(k, "") for k in ("name", "description", "servings", "minutes", "ingredients", "steps", "notes")}
        form["tags"] = f.getlist("tags")
        r, errors = validate(form)
        if not errors and not (db.allow("post", str(u["id"]), 5, 86400) or is_owner(u)):
            errors = ["You can post up to 5 recipes a day. Try again tomorrow."]
        if errors:
            return page(request, "edit.html", 400, r={}, form=form, errors=errors, action="/new")
        base_slug, slug, n = slugify(r["name"]), None, 1
        while True:
            slug = base_slug if n == 1 else f"{base_slug}-{n}"
            if slug not in RESERVED and not db.one("SELECT 1 FROM recipes WHERE slug=?", slug):
                break
            n += 1
        now = time.time()
        db.run("INSERT INTO recipes (slug,user_id,name,description,servings,minutes,ingredients,steps,notes,tags,"
               "created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", slug, u["id"], r["name"], r["description"],
               r["servings"], r["minutes"], json.dumps(r["ingredients"]), json.dumps(r["steps"]),
               json.dumps(r["notes"]), json.dumps(r["tags"]), now, now)
        if not is_owner(u):
            notify(f"New recipe: {r['name']}", f"{u['name']} posted {base}/{slug}\n\nDelete it from that page if it doesn't belong.\n")
        ping([f"{base}/{slug}", f"{base}/"])
        return RedirectResponse(f"/{slug}", status_code=303)

    @app.get("/{slug}/edit", response_class=HTMLResponse)
    def edit_form(request: Request, slug: str):
        u, redirect = need_name(request)
        if redirect:
            return redirect
        r = get_recipe(slug, request)
        if not r or (r["user_id"] != u["id"] and not is_owner(u)):
            return page(request, "404.html", 404)
        form = {"name": r["name"], "description": r["description"], "servings": r["servings"],
                "minutes": r["minutes"] or "", "ingredients": "\n".join(r["ingredients"]),
                "steps": "\n".join(r["steps"]), "notes": "\n".join(r["notes"]), "tags": r["tags"]}
        return page(request, "edit.html", r=r, form=form, errors=[], action=f"/{slug}/edit")

    @app.post("/{slug}/edit", response_class=HTMLResponse)
    async def edit_save(request: Request, slug: str):
        if not same_origin(request):
            return bad_request()
        u, redirect = need_name(request)
        if redirect:
            return redirect
        old = get_recipe(slug, request)
        if not old or (old["user_id"] != u["id"] and not is_owner(u)):
            return page(request, "404.html", 404)
        f = await request.form()
        form = {k: f.get(k, "") for k in ("name", "description", "servings", "minutes", "ingredients", "steps", "notes")}
        form["tags"] = f.getlist("tags")
        r, errors = validate(form)
        if errors:
            return page(request, "edit.html", 400, r=old, form=form, errors=errors, action=f"/{slug}/edit")
        db.run("UPDATE recipes SET name=?,description=?,servings=?,minutes=?,ingredients=?,steps=?,notes=?,tags=?,"
               "updated=? WHERE id=?", r["name"], r["description"], r["servings"], r["minutes"],
               json.dumps(r["ingredients"]), json.dumps(r["steps"]), json.dumps(r["notes"]), json.dumps(r["tags"]),
               time.time(), old["id"])
        return RedirectResponse(f"/{slug}", status_code=303)

    @app.post("/{slug}/delete")
    def delete(request: Request, slug: str):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        r = get_recipe(slug, request)
        if not u or not r or (r["user_id"] != u["id"] and not is_owner(u)):
            return page(request, "404.html", 404)
        db.run("UPDATE recipes SET deleted=1 WHERE id=?", r["id"])
        return RedirectResponse("/me" if r["user_id"] == u["id"] else "/admin", status_code=303)

    # ---- votes and reports
    @app.post("/{slug}/vote")
    def vote(request: Request, slug: str):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        if not u:
            return RedirectResponse(f"/login?next=/{slug}", status_code=303)
        r = get_recipe(slug, request)
        if not r:
            return page(request, "404.html", 404)
        if r["user_id"] != u["id"]:
            if db.one("SELECT 1 FROM votes WHERE user_id=? AND recipe_id=?", u["id"], r["id"]):
                db.tx([("DELETE FROM votes WHERE user_id=? AND recipe_id=?", u["id"], r["id"]),
                       ("UPDATE recipes SET votes=votes-1 WHERE id=?", r["id"])])
            elif db.allow("vote", str(u["id"]), 200, 86400):
                db.tx([("INSERT INTO votes VALUES (?,?,?)", u["id"], r["id"], time.time()),
                       ("UPDATE recipes SET votes=votes+1 WHERE id=?", r["id"])])
        back = request.headers.get("referer", "")
        dest = urlparse(back)
        go = (dest.path or "/") + (f"?{dest.query}" if dest.query else "") if dest.netloc == urlparse(base).netloc else f"/{slug}"
        return RedirectResponse(go + f"#r-{slug}" if go.split("?")[0] == "/" else go, status_code=303)

    @app.post("/{slug}/report", response_class=HTMLResponse)
    def report(request: Request, slug: str, reason: str = Form("")):
        if not same_origin(request):
            return bad_request()
        u = me(request)
        if not u:
            return RedirectResponse(f"/login?next=/{slug}", status_code=303)
        r = get_recipe(slug, request)
        if not r or reason not in REASONS:
            return page(request, "404.html", 404)
        if not db.one("SELECT 1 FROM reports WHERE user_id=? AND recipe_id=?", u["id"], r["id"]):
            db.run("INSERT INTO reports VALUES (?,?,?,?)", u["id"], r["id"], reason, time.time())
            n = db.one("SELECT COUNT(*) AS n FROM reports WHERE recipe_id=?", r["id"])["n"]
            if n >= HIDE_AT_REPORTS and not r["hidden"]:
                db.run("UPDATE recipes SET hidden=1 WHERE id=?", r["id"])
            notify(f"Recipe reported ({REASONS[reason]}): {r['name']}",
                   f"{u['name']} reported {base}/{slug} ({n} report(s){', now hidden' if n >= HIDE_AT_REPORTS else ''}).\n"
                   f"Review: {base}/admin\n")
        return page(request, "recipe.html", r=r, voted=set(), reported=True, jsonld=jsonld(r))

    # ---- owner moderation
    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request):
        u = me(request)
        if not is_owner(u):
            return page(request, "404.html", 404)
        rows = db.q("SELECT r.*, u.name AS author, COUNT(p.user_id) AS reports, GROUP_CONCAT(p.reason) AS why "
                    "FROM recipes r JOIN users u ON u.id=r.user_id LEFT JOIN reports p ON p.recipe_id=r.id "
                    "WHERE r.deleted=0 GROUP BY r.id HAVING reports>0 OR r.hidden=1 ORDER BY r.hidden DESC, reports DESC")
        recent = db.q("SELECT r.*, u.name AS author FROM recipes r JOIN users u ON u.id=r.user_id "
                      "WHERE r.deleted=0 ORDER BY r.created DESC LIMIT 30")
        return page(request, "admin.html", flagged=[dict(x) for x in rows], recent=[dict(x) for x in recent])

    @app.post("/admin/{slug}/{action}")
    def admin_act(request: Request, slug: str, action: str):
        if not same_origin(request) or not is_owner(me(request)):
            return bad_request()
        r = db.one("SELECT * FROM recipes WHERE slug=?", slug)
        if not r:
            return page(request, "404.html", 404)
        if action == "restore":
            db.tx([("UPDATE recipes SET hidden=0 WHERE id=?", r["id"]), ("DELETE FROM reports WHERE recipe_id=?", r["id"])])
        elif action == "hide":
            db.run("UPDATE recipes SET hidden=1 WHERE id=?", r["id"])
        elif action == "delete":
            db.run("UPDATE recipes SET deleted=1 WHERE id=?", r["id"])
        elif action == "ban":
            db.tx([("UPDATE users SET banned=1 WHERE id=?", r["user_id"]),
                   ("UPDATE recipes SET hidden=1 WHERE user_id=?", r["user_id"]),
                   ("DELETE FROM sessions WHERE user_id=?", r["user_id"])])
        return RedirectResponse("/admin", status_code=303)

    # ---- recipe page (last: it catches every other one-segment path)
    @app.get("/{slug}", response_class=HTMLResponse)
    def recipe_page(request: Request, slug: str):
        r = get_recipe(slug, request)
        if not r:
            return page(request, "404.html", 404)
        u = me(request)
        voted = {r["id"]} if u and db.one("SELECT 1 FROM votes WHERE user_id=? AND recipe_id=?", u["id"], r["id"]) else set()
        return page(request, "recipe.html", r=r, voted=voted, jsonld=jsonld(r))

    def jsonld(r: dict) -> str:
        d = {"@context": "https://schema.org", "@type": "Recipe", "name": r["name"], "description": r["description"],
             "author": {"@type": "Person", "name": r["author"] or "cosmoslab"},
             "datePublished": dt.datetime.fromtimestamp(r["created"], dt.UTC).date().isoformat(),
             "recipeYield": f"{r['servings']} servings", "recipeIngredient": r["ingredients"],
             "recipeInstructions": [{"@type": "HowToStep", "text": s, "url": f"{r['url']}#step-{i}"}
                                    for i, s in enumerate(r["steps"], 1)],
             "keywords": ", ".join(r["tags"]), "url": r["url"]}
        if r["minutes"]:
            d["totalTime"] = f"PT{r['minutes']}M"
        return json.dumps(d, ensure_ascii=False).replace("</", "<\\/")

    return app


app = create_app() if os.environ.get("RECIPES_NO_APP") != "1" else None
