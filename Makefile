# Test levels: tests/levels.py; when to run which one: README, section "Тесты".
# Postgres tests need SHOPBOT_TEST_PG_BASE_URL and SHOPBOT_TEST_POSTGRES_URL in the environment;
# without them they are skipped.

PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python)
# Tests run in parallel, one process per core (pytest-xdist); N=0 runs them in this process.
N ?= auto
PYTEST = $(PYTHON) -m pytest -n $(N)
BASE ?= HEAD

.PHONY: test test-commit test-full test-money

# Unit tests and memory fakes: no Postgres, subprocesses, snapshots or mutants.
test:
	$(PYTEST) --level=fast

# Fast, plus the tests that depend on files changed since BASE (default: uncommitted changes).
test-commit:
	$(PYTEST) --level=commit --changed-since=$(BASE)

# Every test.
test-full:
	$(PYTEST) --level=full

# Money rules and mutation tests.
test-money:
	$(PYTEST) --level=money
