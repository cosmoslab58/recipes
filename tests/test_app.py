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
    return TestClient(app)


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
