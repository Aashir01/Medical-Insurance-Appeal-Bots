.PHONY: help install dev test lint run worker sweep migrate migration demo docker seed keys eval rotate deid support faxcheck clean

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

worker:  ## Run the background worker (required: the web process only queues)
	.venv/bin/python -m app.worker

sweep:  ## Run deadline alerts, follow-ups, and the retention sweep once
	.venv/bin/python -m app.worker --sweep

migrate:  ## Apply database migrations
	.venv/bin/alembic upgrade head

migration:  ## Generate a migration from model changes (make migration m="add x")
	.venv/bin/alembic revision --autogenerate -m "$(m)"

eval:  ## Score extraction accuracy against the labelled cases
	.venv/bin/python evals/run_eval.py

rotate:  ## Re-encrypt PHI under a new key (see docs/HIPAA.md)
	.venv/bin/python scripts/rotate_key.py --dry-run

deid:  ## De-identify real denials into eval cases (make deid IN=inbox OUT=evals/cases)
	.venv/bin/python scripts/deidentify.py $(IN)/* --out $(OUT) --report

support:  ## Collect PHI-free diagnostics to send to your software vendor
	.venv/bin/python scripts/support_bundle.py --out support-bundle.json

faxcheck:  ## Verify fax credentials against the live vendor
	.venv/bin/python -m app.services.fax --check

demo:  ## Reset the local DB and load a demo clinic with sample denials
	.venv/bin/python scripts/seed_demo.py

docker:  ## Build and run the full stack with Postgres
	docker compose up --build

clean:  ## Remove local database and caches
	rm -f appeals.db dev.db demo.db
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -rf .pytest_cache
