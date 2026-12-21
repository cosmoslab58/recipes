import re

import pytest
from fastapi.testclient import TestClient

from app import mail
from app.main import create_app

OWNER = "owner@example.com"
H = {"origin": "http://testserver"}


@pytest.fixture
def c(tmp_path):
    mail.OUTBOX.clear()
    app = create_app({"BASE_URL": "http://testserver", "DATA_DIR": str(tmp_path), "OWNER_EMAILS": OWNER,
                      "MAIL_HOST": "", "INDEXNOW_KEY": ""})
    with TestClient(app) as client:
        yield client


def sign_in(c, email, name=None):
    c.post("/login", data={"email": email, "next": "/"}, headers=H)
    import time
    for _ in range(50):
        if mail.OUTBOX:
            break
        time.sleep(0.02)
    link = re.search(r"http://testserver(/login/[^\s?]+)", mail.OUTBOX.pop().get_content()).group(1)
    assert "Sign in" in c.get(link).text
    r = c.post(link, data={"next": "/"}, headers=H, follow_redirects=False)
    assert r.status_code == 303
    if name:
        c.post("/me", data={"name": name, "next": "/"}, headers=H)


RECIPE = {"name": "Garlic Rice", "description": "Fried rice with a lot of garlic.", "servings": "2",
          "minutes": "20", "ingredients": "2 cups cooked rice\n6 garlic cloves", "steps": "Fry garlic.\nAdd rice.",
          "notes": "", "tags": ["side", "quick"]}


def test_seed_recipe_is_public_with_structured_data(c):
    r = c.get("/voodoo-style-chicken-andouille-pasta")
    assert r.status_code == 200 and '"@type": "Recipe"' in r.text and "cottage cheese" in r.text
    assert "voodoo-style-chicken-andouille-pasta" in c.get("/sitemap.xml").text
    assert "Sitemap:" in c.get("/robots.txt").text


def test_post_requires_sign_in_and_name(c):
    assert c.get("/new", follow_redirects=False).headers["location"].startswith("/login")
    sign_in(c, "a@example.com")
    assert c.get("/new", follow_redirects=False).headers["location"].startswith("/me")


def test_post_vote_and_ranking(c):
    sign_in(c, "a@example.com", "Ann")
    r = c.post("/new", data=RECIPE, headers=H, follow_redirects=False)
    assert r.headers["location"] == "/garlic-rice"
    page = c.get("/garlic-rice").text
    assert "Garlic Rice" in page and "By Ann" in page
    # author can't vote their own; another user can, once, and can take it back
    c.post("/garlic-rice/vote", headers=H)
    assert c.get("/").text.index("Garlic Rice") > 0
    c.cookies.clear()
    sign_in(c, "b@example.com", "Bo")
    c.post("/garlic-rice/vote", headers=H)
    c.post("/garlic-rice/vote", headers=H)
    c.post("/garlic-rice/vote", headers=H)
    top = c.get("/").text
    assert top.index("Garlic Rice") < top.index("Voodoo")  # 1 vote beats 0
    assert "Voodoo" in c.get("/?sort=new").text


def test_format_rules(c):
    sign_in(c, "a@example.com", "Ann")
    bad = {**RECIPE, "description": "See my blog at www.example.com for the story", "ingredients": "one"}
    r = c.post("/new", data=bad, headers=H)
    assert r.status_code == 400 and "No links" in r.text and "Ingredients: 2 to 40 lines" in r.text


def test_cross_site_post_refused(c):
    sign_in(c, "a@example.com", "Ann")
    assert c.post("/new", data=RECIPE, headers={"origin": "https://evil.example"}).status_code == 403


def test_reports_hide_and_owner_restores(c):
    sign_in(c, "a@example.com", "Ann")
    c.post("/new", data=RECIPE, headers=H)
    for who in ("b", "d", "e"):
        c.cookies.clear()
        sign_in(c, f"{who}@example.com", who.upper() + "x")
        c.post("/garlic-rice/report", data={"reason": "spam"}, headers=H)
    c.cookies.clear()
    assert c.get("/garlic-rice").status_code == 404
    sign_in(c, OWNER)
    assert "Garlic Rice" in c.get("/admin").text
    c.post("/admin/garlic-rice/restore", headers=H)
    c.cookies.clear()
    assert c.get("/garlic-rice").status_code == 200


def test_search_and_tag(c):
    assert "Voodoo" in c.get("/?q=andouille").text
    assert "Voodoo" not in c.get("/?q=pancake").text
    assert "Voodoo" in c.get("/?tag=dinner").text


def test_used_link_cannot_be_reused(c):
    c.post("/login", data={"email": "z@example.com", "next": "/"}, headers=H)
    import time
    for _ in range(50):
        if mail.OUTBOX:
            break
        time.sleep(0.02)
    link = re.search(r"http://testserver(/login/[^\s?]+)", mail.OUTBOX.pop().get_content()).group(1)
    assert c.post(link, headers=H, follow_redirects=False).status_code == 303
    assert c.post(link, headers=H).status_code == 400


def _google_app(tmp_path, monkeypatch, claims):
    import base64
    import io
    import json as _json

    from app import main as m
    idt = "x." + base64.urlsafe_b64encode(_json.dumps(claims).encode()).decode().rstrip("=") + ".sig"
    monkeypatch.setattr(m.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(_json.dumps({"id_token": idt}).encode()))
    app = create_app({"BASE_URL": "http://testserver", "DATA_DIR": str(tmp_path), "OWNER_EMAILS": OWNER,
                      "MAIL_HOST": "", "GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "sec"})
    return TestClient(app)


def _google_login(c):
    from urllib.parse import parse_qs, urlparse
    assert "Continue with Google" in c.get("/login").text
    r = c.get("/auth/google?next=/new", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    return c.get(f"/auth/google/callback?state={state}&code=abc", follow_redirects=False)


def test_google_sign_in(tmp_path, monkeypatch):
    import time
    c = _google_app(tmp_path, monkeypatch, {"aud": "cid", "iss": "https://accounts.google.com",
                                             "email": "G@Example.com", "email_verified": True, "exp": time.time() + 60})
    r = _google_login(c)
    assert r.status_code == 303 and r.headers["location"] == "/me?next=/new"
    assert "Your account" in c.get("/me").text


def test_google_rejects_wrong_audience(tmp_path, monkeypatch):
    import time
    c = _google_app(tmp_path, monkeypatch, {"aud": "other", "iss": "https://accounts.google.com",
                                             "email": "g@example.com", "email_verified": True, "exp": time.time() + 60})
    assert _google_login(c).status_code == 400


def test_google_hidden_without_client(c):
    assert "Continue with Google" not in c.get("/login").text
    assert c.get("/auth/google").status_code == 404


def test_turnstile_blocks_email_link_without_token(tmp_path, monkeypatch):
    from app import main as m
    seen = []
    monkeypatch.setattr(m, "turnstile_ok", lambda secret, token, ip: seen.append(token) or token == "good")
    c = TestClient(create_app({"BASE_URL": "http://testserver", "DATA_DIR": str(tmp_path), "MAIL_HOST": "",
                               "TURNSTILE_SITEKEY": "sk", "TURNSTILE_SECRET": "ss"}))
    assert 'data-sitekey="sk"' in c.get("/login").text
    mail.OUTBOX.clear()
    assert c.post("/login", data={"email": "a@example.com"}, headers=H).status_code == 400
    assert c.post("/login", data={"email": "a@example.com", "cf-turnstile-response": "good"}, headers=H).status_code == 200
    assert seen == ["", "good"]


def make_token(c, email="t@example.com", name="Tok"):
    sign_in(c, email, name)
    r = c.post("/me/tokens", data={"label": "test"}, headers=H)
    return re.search(r"(cr_[A-Za-z0-9_-]+)", r.text).group(1)


API = {"name": "Egg Bites", "description": "Baked egg and cottage cheese bites.", "servings": 6, "minutes": 30,
       "ingredients": ["6 eggs", "1 cup cottage cheese"], "steps": ["Blend.", "Bake 30 minutes at 350F."],
       "tags": ["breakfast", "high protein"]}


def test_api_read_write(c):
    assert c.get("/api/recipes").json()["recipes"][0]["slug"] == "voodoo-style-chicken-andouille-pasta"
    assert "steps" in c.get("/api/recipes/voodoo-style-chicken-andouille-pasta").json()
    assert c.post("/api/recipes", json=API).status_code == 401
    tok = make_token(c)
    c.cookies.clear()
    auth = {"authorization": f"Bearer {tok}"}
    r = c.post("/api/recipes", json=API, headers=auth)
    assert r.status_code == 201 and r.json()["slug"] == "egg-bites"
    bad = c.post("/api/recipes", json={**API, "description": "go to example.com"}, headers=auth)
    assert bad.status_code == 422 and "No links" in " ".join(bad.json()["problems"])
    assert c.post("/api/recipes/voodoo-style-chicken-andouille-pasta/vote", json={}, headers=auth).json()["votes"] == 1
    assert c.get("/api/openapi.json").status_code == 200 and "llms" not in c.get("/api/openapi.json").text
    assert "/mcp" in c.get("/llms.txt").text and "<rss" in c.get("/feed.xml").text


MH = {"accept": "application/json, text/event-stream", "content-type": "application/json", "mcp-protocol-version": "2025-06-18"}


def rpc(c, method, params=None, headers=None):
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers={**MH, **(headers or {})})
    assert r.status_code == 200, r.text
    return r.json()


def test_mcp_tools(c):
    rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    tools = rpc(c, "tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    hints = {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
    assert all(isinstance(t["annotations"].get(h), bool) for t in tools for h in hints)
    assert {t["name"] for t in tools if not t["annotations"]["readOnlyHint"]} == {"add_recipe", "upvote_recipe"}
    assert names == {"search_recipes", "get_recipe", "list_tags", "add_recipe", "upvote_recipe"}
    found = rpc(c, "tools/call", {"name": "search_recipes", "arguments": {"query": "andouille"}})["result"]
    assert "voodoo" in found["content"][0]["text"]
    got = rpc(c, "tools/call", {"name": "get_recipe", "arguments": {"slug": "voodoo-style-chicken-andouille-pasta"}})["result"]
    assert "cottage cheese" in got["content"][0]["text"]
    no = rpc(c, "tools/call", {"name": "add_recipe", "arguments": {k: API[k] for k in ("name", "description", "servings", "ingredients", "steps")}})
    assert no["result"]["isError"] and "token" in no["result"]["content"][0]["text"]
    tok = make_token(c, "m@example.com", "Mo")
    c.cookies.clear()
    ok = rpc(c, "tools/call", {"name": "add_recipe", "arguments": {k: API[k] for k in ("name", "description", "servings", "ingredients", "steps")}},
             {"authorization": f"Bearer {tok}"})["result"]
    assert not ok["isError"] and "egg-bites" in ok["content"][0]["text"]
    assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={**MH, "host": "evil.example"}).status_code >= 400
def test_privacy(c):
    assert "never shown" in c.get("/privacy").text


def test_google_state_cannot_be_used_as_login_link(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlparse
    c = _google_app(tmp_path, monkeypatch, {})
    r = c.get("/auth/google", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = c.post(f"/login/g:{state}", data={"next": "/"}, headers=H, follow_redirects=False)
    assert r.status_code == 400 and "s" not in r.cookies


def test_next_is_cleaned_in_mail_and_redirects(c):
    mail.OUTBOX.clear()
    c.post("/login", data={"email": "n@example.com", "next": "/\n\nURGENT call 555"}, headers=H)
    assert "URGENT" not in mail.OUTBOX[-1].get_content()
    assert c.get("/login?next=//evil.example").text.count("//evil.example") == 0


def test_lookalike_test_origin_rejected(c):
    r = c.post("/login", data={"email": "x@example.com"}, headers={"origin": "http://testserver.evil.com"})
    assert r.status_code == 403


def test_a_crafted_line_does_not_hold_up_the_site(c):
    import time

    from app.recipe import LINK, validate
    t = time.perf_counter()
    assert not LINK.search("a-" * 200_000)
    assert validate({**RECIPE, "steps": "a-" * 200_000})[1] == ["That is too long for a recipe."]
    assert time.perf_counter() - t < 2
    for bad in ("see my-site.com", "www.x", "http://x", "go to a.IO now"):
        assert "No links or web addresses, anywhere." in validate({**RECIPE, "notes": bad})[1]
    assert validate({**RECIPE, "notes": "Rest 5 min.Then serve."})[1] == []


def test_votes_at_the_same_moment_never_drift(c):
    from concurrent.futures import ThreadPoolExecutor
    sign_in(c, "a@example.com", "Ann")
    c.post("/new", data=RECIPE, headers=H)
    c.cookies.clear()
    tok = make_token(c, "b@example.com", "Bob")
    auth = {"Authorization": f"Bearer {tok}"}
    for on in (True, False, True):
        with ThreadPoolExecutor(12) as ex:
            codes = list(ex.map(lambda _, on=on: c.post("/api/recipes/garlic-rice/vote", json={"up": on}, headers=auth).status_code, range(24)))
        assert set(codes) == {200}
        assert c.get("/api/recipes/garlic-rice").json()["votes"] == int(on)
