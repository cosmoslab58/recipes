# cosmoslab recipes: recipes/*.yaml -> static site (build.py) -> nginx. Public at https://recipes.cosmoslab.dev.

py := "uv run -q --with jinja2 --with pyyaml python"

# Build into site/ and preview at http://localhost:8973
dev:
    {{py}} build.py && cd site && python3 -m http.server 8973

# Build, then check every recipe page, its structured data and every local link.
test:
    {{py}} build.py && python3 tools/check_site.py site

lint:
    docker run --rm -v {{justfile_directory()}}/nginx.conf:/etc/nginx/conf.d/default.conf:ro nginxinc/nginx-unprivileged:alpine nginx -t

deploy-local: test
    ~/.local/opt/apps/current/shared/ops/portainer-deploy.sh --stack recipes --file {{justfile_directory()}}/portainer-stack.yml --image recipes --context {{justfile_directory()}} recipes

prune:
    docker builder prune -f --filter until=72h

# Tell Bing and other IndexNow engines about every page (run after a deploy that adds recipes).
ping:
    python3 tools/indexnow.py d80d1a1e132a116f1a747daa160a9db3
