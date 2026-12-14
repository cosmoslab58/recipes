# cosmoslab recipes

**Recipes without the life story.** Ingredients and steps, ranked by votes. No ads, no pop-ups, no 2,000-word preamble.

| | |
|---|---|
| **Live site** | [recipes.cosmoslab.dev](https://recipes.cosmoslab.dev) |
| **Project page** | [cosmoslab58.github.io/recipes](https://cosmoslab58.github.io/recipes/) |
| **API docs** | [recipes.cosmoslab.dev/api/docs](https://recipes.cosmoslab.dev/api/docs) |
| **MCP server** | `https://recipes.cosmoslab.dev/mcp` |

Every recipe on the site has the same shape, and the shape is enforced:

| Field | Rule |
|---|---|
| Name | up to 80 characters |
| Description | one line, up to 160 |
| Servings, total minutes | numbers |
| Ingredients | 2 to 40 lines |
| Steps | 1 to 20 lines |
| Notes | up to 3 short lines |
| Tags | up to 4, from a fixed list |

No links, no stories, no "jump to recipe" button, because there is nothing to jump past. The best recipes rise by upvotes.

## What it does

- **Post and vote.** Anyone can add a recipe; one upvote per person per recipe. Sort by Top or New, filter by tag, search by name or ingredient.
- **Made for the kitchen.** A print button turns any recipe into one clean page: two columns of tick-box ingredients, then numbered steps.
- **No passwords.** Sign in with an emailed one-time link or with Google. Email addresses are never shown.
- **Built-in moderation.** Rate limits, a robot check (Cloudflare Turnstile), reader reports that hide a recipe after three, and an owner review page.
- **Found by search engines.** schema.org `Recipe` data on every page, a sitemap, an RSS feed and IndexNow pings.

## For developers and AI assistants

**JSON API.** Reading needs no key:

```sh
curl 'https://recipes.cosmoslab.dev/api/recipes?q=chicken&sort=top'
curl 'https://recipes.cosmoslab.dev/api/recipes/voodoo-style-chicken-andouille-pasta'
```

Adding recipes and voting take a personal token, made on your account page and sent as `Authorization: Bearer cr_...`. The full OpenAPI description is at [/api/openapi.json](https://recipes.cosmoslab.dev/api/openapi.json).

**MCP server.** Streamable HTTP at `https://recipes.cosmoslab.dev/mcp`, listed in the [official MCP Registry](https://registry.modelcontextprotocol.io) as `dev.cosmoslab/recipes`. Tools: `search_recipes`, `get_recipe`, `list_tags`, `add_recipe`, `upvote_recipe`. Ask your assistant for "a high-protein dinner under 40 minutes" and it can search, read and cook from the site. Add your token as an `Authorization` header to let it post and vote for you.

```json
{ "mcpServers": { "recipes": { "type": "http", "url": "https://recipes.cosmoslab.dev/mcp" } } }
```

**For language models:** [/llms.txt](https://recipes.cosmoslab.dev/llms.txt).

## Run your own

A family cookbook, a club, a team kitchen: it's one container and one SQLite file.

```sh
git clone https://github.com/cosmoslab58/recipes && cd recipes
cp compose.example.yml compose.yml && cp .env.example .env   # set BASE_URL and OWNER_EMAILS
mkdir -p data && sudo chown 1000:1000 data
docker compose up -d --build
```

Put any HTTPS reverse proxy in front of port 8972 (the example binds it to 127.0.0.1) and set `FORWARDED_ALLOW_IPS` to the address the proxy connects from. Without `MAIL_HOST`, sign-in links are printed to the container log, which is enough to try it out. Turnstile, Google sign-in and IndexNow are optional; see `.env.example`.

Develop locally with [uv](https://docs.astral.sh/uv/) and [just](https://just.systems): `just dev`, `just test`, `just lint`.

**Stack:** Python 3.13, FastAPI, Jinja, SQLite, the official MCP Python SDK. No JavaScript framework; the site works without JavaScript except the print button and the robot check.

## Contributing

Issues and pull requests are welcome. Keep the spirit: fewer features, tighter format, fast pages. Run `just test` and `just lint` before opening a PR.

## License

[MIT](LICENSE)
