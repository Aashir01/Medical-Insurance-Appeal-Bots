.PHONY: help install dev test lint run demo docker seed keys clean

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install:  ## Create .venv and install dependencies
	python3 -m venv .venv
	.venv/bin/pip install --upgrade pip
	.venv/bin/pip install -r requirements.txt

keys:  ## Print freshly generated secrets for your .env
	@echo "SESSION_SECRET=$$(.venv/bin/python -c 'import secrets;print(secrets.token_urlsafe(48))')"
	@echo "PHI_ENCRYPTION_KEY=$$(.venv/bin/python -c 'from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())')"

test:  ## Run the test suite
	.venv/bin/python -m pytest tests/ -q

run:  ## Run the dev server on :8000 (reload enabled)
	.venv/bin/uvicorn app.main:app --reload --port 8000

demo:  ## Reset the local DB and load a demo clinic with sample denials
	.venv/bin/python scripts/seed_demo.py

docker:  ## Build and run the full stack with Postgres
	docker compose up --build

clean:  ## Remove local database and caches
	rm -f appeals.db dev.db demo.db
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -rf .pytest_cache
