# Local development interface. Works with the GNU Make 3.81 that macOS ships.
# Generated files (.env, .env.test, docker-compose.override.yml) are file targets with no
# normal prerequisites, so make never touches one that already exists. Secrets only ever
# travel through the recipe shell's environment: never a make variable, never an argument.

SHELL := /bin/bash
MAKEFLAGS += --no-print-directory
.DEFAULT_GOAL := help

# Everything a target needs before it runs, in order: .env is generated, checked, then
# .env.test is made. Order-only, so an existing file is never touched.
SETUP := env-check .env.test docker-compose.override.yml

.PHONY: help dev sync env-check db migrate check test run worker frontend types

help: ## List the targets
	@awk 'BEGIN { FS = ":.*## " } /^[a-z-]+:.*## / { printf "  %-10s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

dev: ## Full setup (dependencies, files, database, migrations), then check
	@$(MAKE) sync
	@$(MAKE) .env.test docker-compose.override.yml
	@$(MAKE) env-check
	@$(MAKE) db
	@$(MAKE) migrate
	@$(MAKE) check
	@echo "Setup complete. Run 'make run', then open http://localhost:8000/docs for the API docs."

sync: ## Install dependencies
	uv sync

env-check: | .env ## Fail if POSTGRES_PASSWORD or API_TOKEN in .env is unusable, or .env.test has another password
	@set -eu; \
	for name in POSTGRES_PASSWORD API_TOKEN; do \
	  n=$$(awk -v p="$$name=" 'index($$0, p) == 1 { n++ } END { print n + 0 }' .env); \
	  if [ "$$n" != 1 ]; then \
	    echo "make: $$name in .env must be on exactly one $$name=value line (found $$n); fix .env" >&2; \
	    exit 1; \
	  fi; \
	  value=$$(awk -v p="$$name=" 'index($$0, p) == 1 { print substr($$0, length(p) + 1) }' .env); \
	  case "$$value" in \
	    ''|*[!A-Za-z0-9._~-]*) \
	      echo "make: $$name in .env is empty or has characters other than letters, digits and . _ ~ -; fix .env" >&2; \
	      exit 1;; \
	  esac; \
	done; \
	if [ -f .env.test ]; then \
	  pw=$$(awk 'index($$0, "POSTGRES_PASSWORD=") == 1 { print substr($$0, 19) }' .env); \
	  PW="$$pw" awk 'BEGIN { needle = ":" ENVIRON["PW"] "@" } \
	    index($$0, "DATABASE_URL=") == 1 && index($$0, needle) { found = 1 } \
	    END { exit !found }' .env.test || { \
	    echo "make: the password in .env.test does not match POSTGRES_PASSWORD in .env; delete .env.test and run make again" >&2; \
	    exit 1; \
	  }; \
	fi

.env: | .env.example
	@set -eu; \
	command -v openssl >/dev/null 2>&1 || { echo "make: openssl is required to generate .env but was not found" >&2; exit 1; }; \
	pw=$$(openssl rand -hex 32 2>/dev/null) || pw=; \
	tok=$$(openssl rand -hex 32 2>/dev/null) || tok=; \
	for v in "$$pw" "$$tok"; do \
	  printf '%s\n' "$$v" | grep -Eq '^[0-9a-f]{64}$$' || { echo "make: openssl did not produce a 64-character hex value; check that openssl works" >&2; exit 1; }; \
	done; \
	tmp=$$(mktemp .env.tmp.XXXXXX); \
	trap 'rm -f "$$tmp"' EXIT; \
	PW="$$pw" TOK="$$tok" awk 'BEGIN { pw = ENVIRON["PW"]; tok = ENVIRON["TOK"] } \
	  { i = index($$0, ":POSTGRES_PASSWORD@"); \
	    if (index($$0, "DATABASE_URL=") == 1 && i) $$0 = substr($$0, 1, i) pw substr($$0, i + 18); \
	    else if (index($$0, "POSTGRES_PASSWORD=") == 1) $$0 = "POSTGRES_PASSWORD=" pw; \
	    else if (index($$0, "API_TOKEN=") == 1) $$0 = "API_TOKEN=" tok; \
	    print }' .env.example > "$$tmp"; \
	chmod 600 "$$tmp"; \
	mv "$$tmp" .env

.env.test: | .env env-check .env.test.example
	@set -eu; \
	pw=$$(awk 'index($$0, "POSTGRES_PASSWORD=") == 1 { print substr($$0, 19) }' .env); \
	tmp=$$(mktemp .env.test.tmp.XXXXXX); \
	trap 'rm -f "$$tmp"' EXIT; \
	PW="$$pw" awk 'BEGIN { pw = ENVIRON["PW"] } \
	  { i = index($$0, ":POSTGRES_PASSWORD@"); \
	    if (index($$0, "DATABASE_URL=") == 1 && i) $$0 = substr($$0, 1, i) pw substr($$0, i + 18); \
	    print }' .env.test.example > "$$tmp"; \
	chmod 600 "$$tmp"; \
	mv "$$tmp" .env.test

docker-compose.override.yml:
	@set -eu; \
	tmp=$$(mktemp docker-compose.override.tmp.XXXXXX); \
	trap 'rm -f "$$tmp"' EXIT; \
	printf 'services:\n  db:\n    ports:\n      - "127.0.0.1:5432:5432"\n' > "$$tmp"; \
	chmod 644 "$$tmp"; \
	mv "$$tmp" docker-compose.override.yml

db: | $(SETUP) ## Start Postgres and make sure the budget_test database exists
	@set -eu; \
	docker info >/dev/null 2>&1 || { echo "make: Docker is not running; start Docker and try again" >&2; exit 1; }; \
	v=$$(docker compose version --short 2>/dev/null) || v=; \
	v=$${v#v}; \
	IFS=. read -r a b c _ <<< "$$v"; \
	c=$${c%%[!0-9]*}; \
	case "$${a:-x}.$${b:-x}.$${c:-x}" in \
	  *[!0-9.]*) a=0; b=0; c=0;; \
	esac; \
	if [ $$((a * 1000000 + b * 1000 + c)) -lt 2001001 ]; then \
	  echo "make: Docker Compose 2.1.1 or later is required (found '$$v')" >&2; \
	  exit 1; \
	fi; \
	docker compose up -d --wait db; \
	tries=0; \
	until docker compose exec -T db pg_isready -q -U budget -h 127.0.0.1; do \
	  tries=$$((tries + 1)); \
	  if [ "$$tries" -ge 30 ]; then \
	    echo "make: Postgres did not accept connections within 30 seconds" >&2; \
	    exit 1; \
	  fi; \
	  sleep 1; \
	done; \
	found=$$(docker compose exec -T db psql -U budget -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = 'budget_test'"); \
	if [ "$$found" = 1 ]; then \
	  echo "budget_test already exists"; \
	else \
	  docker compose exec -T db psql -U budget -d postgres -c 'CREATE DATABASE budget_test OWNER budget;' >/dev/null; \
	  echo "budget_test created"; \
	fi

migrate: | $(SETUP) ## Apply migrations to the development database
	uv run alembic upgrade head

check: | $(SETUP) ## Run ruff, the format check, mypy and pytest
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pytest

test: | $(SETUP) ## Run pytest only
	uv run pytest

run: | $(SETUP) ## Start the development server with reload
	uv run uvicorn app.main:app --reload

worker: | $(SETUP) ## Run the background import worker
	uv run python -m app.worker

frontend: ## Start the frontend dev server (Vite) on http://localhost:5173, proxied to the API
	@[ -d frontend/node_modules ] || npm --prefix frontend ci
	npm --prefix frontend run dev

types: ## Regenerate the frontend's API types from openapi.json
	@[ -d frontend/node_modules ] || npm --prefix frontend ci
	npm --prefix frontend run gen:types
