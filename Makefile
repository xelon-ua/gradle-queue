.PHONY: check lint test
PYTHON ?= python3

check: lint test ## Everything CI runs

lint:
	uvx ruff@0.14.10 check .
	uvx mypy@1.19.1 --python-version 3.9 --platform darwin gradle_queue
	uvx mypy@1.19.1 --python-version 3.9 --platform linux gradle_queue

test:
	$(PYTHON) tests/run.py
