# cosmoslab recipes

Public recipe site at https://recipes.cosmoslab.dev, open to search engines.

- One recipe = one file in `recipes/`, named `lowercase-words.yaml`. The file name is the page address.
- Fields: `name`, `description`, `added` (date), `servings`, `ingredients` (list), `steps` (list of `title` + `text`);
  optional `category`, `cuisine`, `tags`, `notes`.
- `build.py` turns them into static pages with schema.org Recipe data (what Google reads), a sitemap and robots.txt.
- `just test` builds and checks links, structured data and the sitemap. `just dev` previews on :8973.
- Deploy on bodhi: `just deploy-local` (Portainer stack `recipes`, port 8972, edge Caddy block `recipes.cosmoslab.dev`).

No photos unless they are real photos of the dish.
