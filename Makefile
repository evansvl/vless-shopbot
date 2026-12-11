# Test levels: tests/levels.py; when to run which one: README, section "Тесты".
# Postgres: test-commit, test-full and test-money use SHOPBOT_TEST_PG_BASE_URL and SHOPBOT_TEST_POSTGRES_URL
# from the environment; without them tests/with_postgres.py starts a disposable container (Docker).

PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python)
# Tests run in parallel, one process per core (pytest-xdist); N=0 runs them in this process.
N ?= auto
PYTEST = $(PYTHON) -m pytest -n $(N)
BASE ?= HEAD
WITH_POSTGRES = $(PYTHON) tests/with_postgres.py

.PHONY: test test-commit test-full test-money

# Unit tests and memory fakes: no Postgres, subprocesses, snapshots or mutants.
test:
	$(PYTEST) --level=fast

# Fast, plus the tests that depend on files changed since BASE (default: uncommitted changes).
test-commit:
	$(WITH_POSTGRES) $(PYTEST) --level=commit --changed-since=$(BASE)

# Every test.
test-full:
	$(WITH_POSTGRES) $(PYTEST) --level=full

# Money rules and mutation tests.
test-money:
	$(WITH_POSTGRES) $(PYTEST) --level=money
