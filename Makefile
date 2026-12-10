# Local development interface. Works with the GNU Make 3.81 that macOS ships.
# Generated files (.env, .env.test, docker-compose.override.yml) are file targets with no
# normal prerequisites, so make never touches one that already exists. Secrets only ever
# travel through the recipe shell's environment: never a make variable, never an argument.

SHELL := /bin/bash
MAKEFLAGS += --no-print-directory
.DEFAULT_GOAL := help

.PHONY: help sync env-check

help: ## List the targets
	@awk 'BEGIN { FS = ":.*## " } /^[a-z-]+:.*## / { printf "  %-10s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

sync: ## Install dependencies
	uv sync

env-check: | .env ## Fail if .env has a missing, empty, duplicated or quoted POSTGRES_PASSWORD or API_TOKEN
	@set -eu; \
	for name in POSTGRES_PASSWORD API_TOKEN; do \
	  n=$$(awk -v p="$$name=" 'index($$0, p) == 1 { n++ } END { print n + 0 }' .env); \
	  if [ "$$n" != 1 ]; then \
	    echo "make: $$name in .env must be on exactly one $$name=value line (found $$n); fix .env" >&2; \
	    exit 1; \
	  fi; \
	  value=$$(awk -v p="$$name=" 'index($$0, p) == 1 { print substr($$0, length(p) + 1) }' .env); \
	  case "$$value" in \
	    ''|*[[:space:]]*|*\'*|*\"*) \
	      echo "make: $$name in .env is empty or contains spaces or quotes; fix .env" >&2; \
	      exit 1;; \
	  esac; \
	done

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
	printf 'services:\n  db:\n    ports:\n      - "5432:5432"\n' > "$$tmp"; \
	chmod 644 "$$tmp"; \
	mv "$$tmp" docker-compose.override.yml
