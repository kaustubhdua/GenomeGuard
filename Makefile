PY ?= .venv/bin/python
PIP ?= .venv/bin/pip

.PHONY: setup seed run verify test test-postgres pg-test-db eval eval-smoke eval-cumulative eval-cumulative-smoke eval-twin eval-twin-smoke eval-arms eval-arms-smoke demo lint fetch-real real-trios eval-real fetch-duo federated bench ui-smoke non-demo-ui-smoke live-ui-smoke deploy-smoke demo-relational

setup:
	python3 -m venv .venv
	$(PIP) install --upgrade pip "setuptools>=84.1.0"
	$(PIP) install -e ".[dev]"

seed:
	PYTHONPATH=backend $(PY) -m app.data.seed

run:
	$(PY) -m uvicorn app.main:app --app-dir backend --reload --port 8000

verify:
	@PY=$(PY) scripts/verify.sh $(ARGS)

test:
	$(PY) -m pytest -q

# The PRODUCTION persistence layer. These tests skip silently without a real PostgreSQL, which is
# how two of them went stale unnoticed, so this target fails loudly instead of skipping.
test-postgres:
	@test -n "$$GG_TEST_DATABASE_URL" || { \
		echo "GG_TEST_DATABASE_URL is not set. Get a disposable local cluster with:"; \
		echo '  eval "$$(scripts/pg_test_db.sh)"'; exit 1; }
	$(PY) -m pytest backend/tests/test_postgres_integration.py \
		backend/tests/test_postgres_store.py \
		backend/tests/test_postgres_backup_restore_script.py -q

# Print the export line for a disposable local cluster: eval "$(make -s pg-test-db)"
pg-test-db:
	@./scripts/pg_test_db.sh

lint:
	.venv/bin/ruff check backend scripts
	@if command -v shellcheck >/dev/null 2>&1; then \
		shellcheck scripts/*.sh; \
	else \
		echo "note: shellcheck is not installed, so scripts/*.sh were NOT checked"; \
		echo "      install it with: apt-get install -y shellcheck"; \
	fi

eval:
	PYTHONPATH=backend $(PY) -m redteam.run_eval

eval-smoke:
	PYTHONPATH=backend $(PY) -m redteam.run_eval --quick

# Compares no monitoring / sliding window / cumulative disclosure firewall on the same
# attackers and benign traffic. Regenerates docs/cumulative-eval.{json,md}.
eval-cumulative:
	PYTHONPATH=backend $(PY) -m redteam.run_cumulative_eval

eval-cumulative-smoke:
	PYTHONPATH=backend $(PY) -m redteam.run_cumulative_eval --quick

# What a synthetic genetic twin costs and what it still leaks. Exits non-zero if the risk metrics
# stop catching a generator rigged to copy whole real people.
eval-twin:
	PYTHONPATH=backend $(PY) -m redteam.run_twin_eval

eval-twin-smoke:
	PYTHONPATH=backend $(PY) -m redteam.run_twin_eval --quick

# Phase 4: role-based access control, per-query checks, the window monitor and the cumulative
# firewall on one workload. Exits non-zero if RBAC stops leaking or the firewall starts.
eval-arms:
	PYTHONPATH=backend $(PY) -m redteam.run_arms_eval

eval-arms-smoke:
	PYTHONPATH=backend $(PY) -m redteam.run_arms_eval --quick

# End-to-end sample workflow. Starts a throwaway server on a fresh database and checks each step.
demo:
	rm -f /tmp/gg-demo.sqlite3
	GG_DB_PATH=/tmp/gg-demo.sqlite3 GG_ALLOW_TAMPER_DEMO=true GG_ADMIN_API_KEY=demo-admin-key PYTHONPATH=backend \
		$(PY) -m uvicorn app.main:app --port 8765 > /tmp/gg-demo.log 2>&1 & echo $$! > /tmp/gg-demo.pid
	sleep 8
	GG_ADMIN_API_KEY=demo-admin-key $(PY) scripts/demo.py --base http://127.0.0.1:8765; code=$$?; kill `cat /tmp/gg-demo.pid`; exit $$code

demo-relational:
	rm -f /tmp/gg-relational.sqlite3
	GG_DB_PATH=/tmp/gg-relational.sqlite3 GG_ADMIN_API_KEY=demo-admin-key PYTHONPATH=backend \
		$(PY) -m uvicorn app.main:app --port 8766 > /tmp/gg-relational.log 2>&1 & echo $$! > /tmp/gg-relational.pid
	sleep 8
	GG_ADMIN_API_KEY=demo-admin-key $(PY) scripts/demo_relational.py --base http://127.0.0.1:8766; code=$$?; kill `cat /tmp/gg-relational.pid`; exit $$code

# --- real open data (run on YOUR machine; needs internet). See backend/app/data/real.py ---
fetch-real:
	PYTHONPATH=backend $(PY) -m app.data.real build --out data_real/1000g_chr22.npz
	@echo "now: GG_REAL_COHORT_FILE=data_real/1000g_chr22.npz make seed && make run"

# Real FAMILIES: build from the high-coverage 1000 Genomes release (602 trios). Download one
# chromosome's phased VCF and the 3,202-sample pedigree yourself (see docs/real-data.md), then:
#   make real-trios VCF=path/to/chr22.vcf.gz PED=path/to/pedigree.txt
real-trios:
	@test -n "$(VCF)" -a -n "$(PED)" || (echo "usage: make real-trios VCF=<vcf.gz> PED=<pedigree>"; exit 2)
	PYTHONPATH=backend $(PY) -m app.data.real build --vcf $(VCF) --ped $(PED) --out data_real/1000g_trios.npz
	@echo "now: GG_REAL_COHORT_FILE=data_real/1000g_trios.npz GG_DB_PATH=data_real/gg.sqlite3 make run"

# Red-team evaluation on a real cohort file: make eval-real COHORT=data_real/1000g_trios.npz
eval-real:
	@test -n "$(COHORT)" || (echo "usage: make eval-real COHORT=<cohort.npz>"; exit 2)
	PYTHONPATH=backend $(PY) -m redteam.run_eval --cohort $(COHORT)

bench:
	PYTHONPATH=backend $(PY) scripts/bench.py

fetch-duo:
	PYTHONPATH=backend $(PY) -m app.data.duo

federated:
	PYTHONPATH=backend $(PY) -m app.core.federated

# Read-only checks against an already deployed synthetic demo; never prints demo keys.
deploy-smoke:
	@test -n "$(URL)" || (echo "usage: make deploy-smoke URL=https://your-service.onrender.com"; exit 2)
	$(PY) scripts/deploy_smoke.py --base $(URL)

# Drives the real UI in a headless browser (needs: pip install playwright && playwright install chromium)
ui-smoke:
	rm -f /tmp/gg-ui-smoke.sqlite3
	GG_DB_PATH=/tmp/gg-ui-smoke.sqlite3 GG_ALLOW_TAMPER_DEMO=true PYTHONPATH=backend \
		$(PY) -m uvicorn app.main:app --port 8767 > /tmp/gg-ui-smoke.log 2>&1 & echo $$! > /tmp/gg-ui-smoke.pid
	sleep 8
	@set -e; trap 'kill `cat /tmp/gg-ui-smoke.pid`' EXIT; \
		$(PY) scripts/deploy_smoke.py --base http://127.0.0.1:8767; \
		$(PY) scripts/live_ui_smoke.py --base http://127.0.0.1:8767; \
		$(PY) scripts/ui_smoke.py --base http://127.0.0.1:8767; \
		$(PY) scripts/research_ui_smoke.py --base http://127.0.0.1:8767; \
		$(PY) scripts/non_demo_ui_smoke.py --base http://127.0.0.1:8767

# Mocked API checks for non-demo browser sign-in and suppression of synthetic-only UI.
non-demo-ui-smoke:
	$(PY) scripts/non_demo_ui_smoke.py --base http://127.0.0.1:8767

# Read-only browser acceptance against an already deployed service. Does not mutate demo state.
live-ui-smoke:
	@test -n "$(URL)" || (echo "usage: make live-ui-smoke URL=https://your-service.onrender.com"; exit 2)
	$(PY) scripts/live_ui_smoke.py --base $(URL)
