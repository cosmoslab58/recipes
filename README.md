# cosmoslab recipes

Public, no-nonsense recipe site at https://recipes.cosmoslab.dev. Anyone can post in a fixed format
(name, one-line description, servings, minutes, ingredients, steps, up to 3 notes, fixed tags; no links,
no stories) and upvote. Top = most votes; New = newest.

- Sign-in: an emailed one-time link (20 min), sent through the house mail relay; no passwords. Emails are never shown.
- Posts go live instantly; 5 a day per person. Signed-in readers can report; 3 reports hide a recipe until the
  owner reviews it at /admin (keep, delete, ban the author). The owner gets an email for every new recipe and report.
- Owners: `OWNER_EMAILS` in `~/.secrets/recipes.env` (with `INDEXNOW_KEY`; new recipes are pinged to IndexNow).
- `recipes/*.yaml` are seed recipes, published once under the owner's account.
- Stack: FastAPI + Jinja + SQLite (`/home/nathan/data/recipes`). Portainer stack `recipes`, port 8972,
  edge Caddy block `recipes.cosmoslab.dev`. Push to main tests and deploys.
