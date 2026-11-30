SHELL := /bin/bash
VENV  ?= .venv
PY    ?= $(VENV)/bin/python

openapi:  ## regenerate docs/openapi.json from the code
	@./scripts/openapi.sh

report:  ## rebuild docs/report/report.pdf and enforce the two-page budget
	@./scripts/report.sh

verify:  ## run every gate the way CI does (lint, tests, contract, secrets, compose)
	@./scripts/verify.sh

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
