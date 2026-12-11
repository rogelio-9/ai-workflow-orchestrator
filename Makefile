.PHONY: proto

PROTO_DIR := proto
GEN_DIR := gen

proto:
	@mkdir -p $(GEN_DIR)
	python -m grpc_tools.protoc \
		-I $(PROTO_DIR) \
		--python_out=$(GEN_DIR) \
		--grpc_python_out=$(GEN_DIR) \
		$(PROTO_DIR)/*.proto
	@echo "generated stubs in $(GEN_DIR)/"
.PHONY: venvs test

# One venv per service, each from its own requirements. A shared venv hid five
# missing-dependency bugs: code importing a package that was installed for a
# different service passes locally and fails in the image.
venvs:
	@for svc in orchestrator llm-gateway api-gateway workers; do \
		req="services/$$svc/requirements-dev.txt"; \
		[ -f "$$req" ] || req="services/$$svc/requirements.txt"; \
		echo "--- $$svc"; \
		python3 -m venv services/$$svc/.venv; \
		services/$$svc/.venv/bin/pip install -q -r $$req; \
	done

# Declared here rather than assumed from the shell. Tests were passing only
# because these happened to be exported in one terminal, which is the same
# class of bug as the shared venv: the environment I verify in is not the
# environment anyone else gets. Ports are the host-side mappings in
# docker-compose.yml; the suites skip themselves when nothing is listening.
TEST_ENV := \
	DATABASE_URL=postgresql+psycopg2://orchestrator:orchestrator@localhost:5432/orchestrator \
	REDIS_URL=redis://localhost:6379 \
	KAFKA_BOOTSTRAP_SERVERS=localhost:9092 \
	LLM_GATEWAY_GRPC=localhost:50052

test:
	@cd services/orchestrator && $(TEST_ENV) .venv/bin/python -m pytest -q
	@cd services/llm-gateway  && $(TEST_ENV) .venv/bin/python -m pytest -q
	@cd services/api-gateway  && $(TEST_ENV) .venv/bin/python -m pytest -q
	@cd services/workers      && $(TEST_ENV) .venv/bin/python -m pytest -q
	@cd frontend && npm test --silent

.PHONY: web token seed env migrate

# Not in docker-compose: the dev server wants fast reloads and a terminal, and
# containerising it buys nothing until there is something to deploy.
web:
	@cd frontend && npm run dev

# Mints a development JWT and writes it into frontend/.env.local.
#
# Writing the file rather than printing it: the token lives 12 hours, so this
# runs at the start of most sessions, and a copy-paste step that often is a
# step that eventually gets done wrong. JWT_SECRET is passed through the
# environment so it stays out of shell history.
#
# Still a token and not the signing key -- the frontend needs to call the
# gateway, not to mint identities. Override the owner with USER_ID=...
USER_ID ?= 11111111-1111-1111-1111-111111111111

token:
	@JWT_SECRET=$$(grep '^JWT_SECRET' .env | cut -d= -f2-) \
		services/api-gateway/.venv/bin/python scripts/mint_token.py $(USER_ID) \
		> /tmp/.wf_token
	@printf 'GATEWAY_URL=http://localhost:4000/graphql\nDEV_TOKEN=%s\n' \
		"$$(cat /tmp/.wf_token)" > frontend/.env.local
	@rm -f /tmp/.wf_token
	@echo "wrote frontend/.env.local for $(USER_ID) (valid 12h)"
	@echo "restart 'make web' to pick it up"

# Creates the demo workflows through the API, so they go through the same
# validation a user's would. Defaults to mock:echo so it works with no API key;
# SEED_MODEL=gemini:gemini-flash-lite-latest for real output.
SEED_MODEL ?= mock:echo

seed:
	@JWT_SECRET=$$(grep '^JWT_SECRET' .env | cut -d= -f2-) \
		SEED_MODEL=$(SEED_MODEL) \
		services/api-gateway/.venv/bin/python scripts/seed_demos.py $(USER_ID)

# Writes .env with a freshly generated signing key. Refuses to clobber an
# existing one, because overwriting JWT_SECRET invalidates every token already
# issued and the failure looks like a broken login rather than a lost secret.
env:
	@test ! -f .env || { echo ".env already exists; delete it first if you mean to regenerate"; exit 1; }
	@sed "s|^JWT_SECRET=.*|JWT_SECRET=$$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')|" \
		.env.example > .env
	@echo "wrote .env with a generated JWT_SECRET"

# The orchestrator runs this on startup; this target is for applying a new
# migration without restarting it.
migrate:
	@docker compose exec orchestrator alembic upgrade head

.PHONY: loadtest

# Headless Locust against the running compose stack. Results land in
# loadtest/results/ (gitignored) and a markdown summary is printed for the
# README. Scale the workers first to compare: the interesting number is how
# end-to-end p99 moves with llm-worker replicas at the same offered load.
#   docker compose up -d --scale llm-worker=3 llm-worker
USERS ?= 20
SPAWN_RATE ?= 5
DURATION ?= 2m
PACING_SECONDS ?= 2.5
# compose or k3d. Only changes how the summary describes the worker count.
TARGET ?= compose

loadtest:
	@test -x loadtest/.venv/bin/locust || { python3 -m venv loadtest/.venv && loadtest/.venv/bin/pip install -q -r loadtest/requirements.txt; }
	@mkdir -p loadtest/results
	@stamp=$$(date +%Y%m%d-%H%M%S); \
	if [ "$(TARGET)" = k3d ]; then \
		workers="autoscaled (k3d, max 3)"; \
	else \
		workers=$$(docker compose ps -q llm-worker 2>/dev/null | wc -l | tr -d ' '); \
	fi; \
	JWT_SECRET=$$(grep '^JWT_SECRET' .env | cut -d= -f2-) \
	PACING_SECONDS=$(PACING_SECONDS) \
	loadtest/.venv/bin/locust -f loadtest/locustfile.py --headless \
		--host http://localhost:4000 \
		-u $(USERS) -r $(SPAWN_RATE) -t $(DURATION) \
		--csv loadtest/results/$$stamp --only-summary; \
	loadtest/.venv/bin/python loadtest/summarize.py loadtest/results/$${stamp}_stats.csv \
		"$(USERS) users, one run each per $(PACING_SECONDS)s, $(DURATION), $$workers llm-worker(s), mock:echo, $$(git rev-parse --short HEAD)"

.PHONY: k8s-up k8s-down k8s-forward k8s-watch

# The same system on a local k3s cluster, with llm and tool workers
# autoscaled on Kafka consumer lag by KEDA. See k8s/50-autoscaling.yaml.
k8s-up:
	@scripts/k8s-up.sh

k8s-down:
	@k3d cluster delete orchestrator
	@k3d registry delete orchestrator-registry 2>/dev/null || true

# Leave running. Puts the cluster's api-gateway where compose's would be, so
# make seed, make token, make web and make loadtest work unchanged.
k8s-forward:
	@kubectl -n orchestrator port-forward svc/api-gateway 4000:4000

k8s-watch:
	@scripts/k8s-watch.sh
