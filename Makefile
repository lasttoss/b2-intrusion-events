.PHONY: openapi report verify image deploy help venv test lint hooks ai-review ai-review-branch

SHELL := /bin/bash
VENV  ?= .venv
PY    ?= $(VENV)/bin/python

openapi:  ## regenerate docs/openapi.json from the code
	@./scripts/openapi.sh

report:  ## rebuild docs/report/report.pdf and enforce the two-page budget
	@./scripts/report.sh

verify:  ## run every gate the way CI does (lint, tests, contract, secrets, compose)
	@./scripts/verify.sh

image:  ## build the docker image locally (tag: b2-intrusion-events:dev)
	@docker build -t b2-intrusion-events:dev -f app/Dockerfile .

deploy:  ## run a pulled image: make deploy IMAGE=ghcr.io/<owner>/b2-intrusion-events:v1.0.0
	@test -n "$(IMAGE)" || { echo "usage: make deploy IMAGE=ghcr.io/<owner>/b2-intrusion-events:v1.0.0"; exit 1; }
	@IMAGE="$(IMAGE)" docker compose --profile multi pull
	@IMAGE="$(IMAGE)" docker compose --profile multi up -d
	@echo "deployed $(IMAGE); console on http://localhost:$${API_PORT:-8090}"

help:            ## show targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | sed 's/:.*##/\t/'

venv:            ## create .venv and install the pinned dev dependencies
	uv venv $(VENV) --python 3.12 && uv pip install --python $(PY) -r app/requirements-dev.txt

test:            ## run the unit tests
	$(PY) -m pytest -q

lint:            ## ruff over app, tools and tests
	$(VENV)/bin/ruff check app tools tests

hooks:           ## use the repository hooks (AI diff review on commit)
	git config core.hooksPath .githooks && echo "hooks installed from .githooks"

ai-review:       ## ask the OpenAI-compatible endpoint to review the staged diff
	$(PY) tools/ai_diff_review.py --staged

ai-review-branch: ## review everything on this branch against dev
	$(PY) tools/ai_diff_review.py --base dev
