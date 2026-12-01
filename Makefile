.PHONY: test-alerts openapi report verify image deploy help venv test cov lint hooks ai-review ai-review-branch up down seed data models clean monitor monitor-off chart chart-demo

SHELL := /bin/bash
VENV  ?= .venv
PY    ?= $(VENV)/bin/python

openapi:  ## regenerate docs/openapi.json from the code
	@./scripts/openapi.sh

report:  ## rebuild docs/report/report.pdf and enforce the two-page budget
	@./scripts/report.sh

verify:  ## run every gate the way CI does (lint, tests, contract, secrets, compose)
	@./scripts/verify.sh

up:  ## create ./out, then build and start the whole stack (README Path A)
	@./scripts/preflight.sh
	@docker compose --profile multi up -d --build
	@echo "console on http://localhost:$${API_PORT:-8090} -- seed it with: make seed"

down:  ## stop the stack, keep the state in ./out
	@docker compose --profile multi down

seed:  ## register the demo cameras and RoIs through the API (safe to run twice; API=… overrides the host)
	@./scripts/seed.sh

data:  ## put the four demo clips in ./data (DATA_ZIP=<sample archive>.zip, or ARGS="--from /path/to/clips")
	@./scripts/fetch_data.sh $(if $(DATA_ZIP),--zip $(DATA_ZIP)) $(ARGS)

models:  ## export the four ONNX sizes with ultralytics (needs torch; the 640 model is committed)
	@./scripts/fetch_models.sh

monitor:  ## optional Prometheus + Grafana on top of the running stack (:9091 metrics, :3000 dashboards)
	docker compose -f compose.yaml -f deploy/monitor/compose.monitor.yaml up -d prometheus grafana
	@printf 'prometheus: http://localhost:%s\ngrafana:    http://localhost:%s  (dashboard "B2 - intrusion events overview")\n' \
		"$${PROMETHEUS_PORT:-9091}" "$${GRAFANA_PORT:-3000}"

test-alerts:  ## promtool unit tests: does every rule in deploy/monitor fire, and stay quiet when it should
	docker run --rm -v "$$PWD/deploy/monitor:/t" --entrypoint promtool prom/prometheus:v2.55.1 test rules /t/tests/alerts.test.yml

monitor-off:  ## stop and remove the monitoring containers (keeps their volumes)
	docker compose -f compose.yaml -f deploy/monitor/compose.monitor.yaml rm -sf prometheus grafana

chart:  ## lint and render the helm chart (no cluster needed)
	helm lint deploy/helm/b2-intrusion-events
	helm template b2 deploy/helm/b2-intrusion-events -n b2 > /dev/null && echo "template: ok"

chart-demo:  ## render every optional object too (demo inputs, HPA, PDB)
	helm template b2 deploy/helm/b2-intrusion-events -n b2 --set demo.enabled=true --set autoscaling.enabled=true --set podDisruptionBudget.enabled=true > /dev/null && echo "template (all options): ok"

clean:  ## wipe generated state: stop the stack, empty ./out, keep the volume source in git
	@docker compose --profile multi down 2>/dev/null || true
	@rm -rf out && mkdir -p out && touch out/.gitkeep
	@echo "state wiped: ./out is empty again"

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

test:            ## run the unit tests (no coverage, fast)
	$(PY) -m pytest -q

cov:             ## unit tests with the 80 % coverage floor the CI enforces
	$(PY) -m pytest --cov=app --cov-report=term-missing

lint:            ## ruff over app, tools and tests
	$(VENV)/bin/ruff check app tools tests

hooks:           ## use the repository hooks (AI diff review on commit)
	git config core.hooksPath .githooks && echo "hooks installed from .githooks"

ai-review:       ## ask the OpenAI-compatible endpoint to review the staged diff
	$(PY) tools/ai_diff_review.py --staged

ai-review-branch: ## review everything on this branch against dev
	$(PY) tools/ai_diff_review.py --base dev
