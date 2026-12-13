# cosmoslab recipes: public recipe site with email-link sign-in and upvotes. https://recipes.cosmoslab.dev

py := "uv run -q --python 3.13 --with-requirements requirements.txt"

# Run locally at http://localhost:8973 (no mail: sign-in links print nowhere; use the tests)
dev:
    mkdir -p .dev && DATA_DIR=.dev BASE_URL=http://localhost:8973 {{py}} uvicorn app.main:app --port 8973 --reload

test:
    RECIPES_NO_APP=1 {{py}} --with pytest --with httpx pytest -q

lint:
    uvx ruff check --line-length 130 app tests

deploy-local: test lint
    ~/.local/opt/apps/current/shared/ops/portainer-deploy.sh --stack recipes --file {{justfile_directory()}}/portainer-stack.yml --image recipes --context {{justfile_directory()}} recipes

prune:
    docker builder prune -f --filter until=72h
