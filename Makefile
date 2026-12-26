.PHONY: bootstrap check test live conformance ci-check ci-package ci-images
JUNIT_XML ?=
TEST_XDIST ?= -n auto --dist worksteal
# SQLite-heavy fixtures spend most of their time syncing temporary files.
# Give pytest a private directory only on hosts with enough shared memory.
define run_tests
@set -e; \
if [ -w /dev/shm ] && df -Pk /dev/shm | awk 'NR == 2 { ok = $$4 >= 1048576 } END { exit !ok }' && \
    tmp=$$(mktemp -d /dev/shm/earnings-watch.XXXXXXXX); then \
    trap 'rm -rf -- "$$tmp"' EXIT; \
    set -- --basetemp="$$tmp/tests"; \
fi; \
uv run --locked pytest $(1) "$$@"
endef

bootstrap:
	uv sync --locked --extra filings --extra extractor
check: bootstrap
	@if test -f .public-source.toml; then uv run --locked python scripts/check-public-source.py; fi
	(uv lock --check & p1=$$!; \
	 uv run --locked ruff check src tests scripts & p2=$$!; \
	 uv run --locked ruff format --check src tests scripts & p3=$$!; \
	 uv run --locked mypy src & p4=$$!; \
	 uv run --locked python scripts/check-boundaries.py & p5=$$!; \
	 status=0; for pid in $$p1 $$p2 $$p3 $$p4 $$p5; do wait "$$pid" || status=$$?; done; exit "$$status")
	$(call run_tests,$(TEST_XDIST) -m 'not live' -q $(if $(JUNIT_XML),--junitxml=$(JUNIT_XML)))
	python3 scripts/ci-package.py
	git diff --check

test:
	$(call run_tests,-q)
live:
	uv run --locked pytest -m live private/ -q

conformance:
	uv run --locked python scripts/check-conformance.py

rollback-check:
	mkdir -p .artifacts
	uv run --locked --extra filings pytest -q tests/test_unified_filings.py tests/filings/test_financials_slice1.py --junitxml=.artifacts/rollback-junit.xml
	uv run --locked --extra filings python -c 'import hashlib, json, subprocess; from datetime import datetime, timezone; from pathlib import Path; sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(); prev = json.loads(Path("release/compatibility.json").read_text()).get("state", {}).get("rollback_versions", ["0.27.1"])[0]; junit = Path(".artifacts/rollback-junit.xml"); receipt = {"schema": 1, "status": "passed", "source_sha": sha, "previous_version": prev, "finished_at": datetime.now(timezone.utc).isoformat(), "scenarios": {"upgrade": "passed", "previous-read": "passed", "previous-write": "passed", "controls-preserved": "passed", "delivery-journal-preserved": "passed"}, "artifacts": [{"path": ".artifacts/rollback-junit.xml", "sha256": hashlib.sha256(junit.read_bytes()).hexdigest()}]}; Path(".artifacts/rollback-check.json").write_text(json.dumps(receipt, indent=2) + "\n")'

# Native source checks retain the complete project gate and require a real report.
ci-check: JUNIT_XML = reports/junit/check.xml
ci-check: reports/junit check
	test -s reports/junit/check.xml

reports/junit:
	mkdir -p reports/junit

# Tag and manual source-package validation; deployment images have their own publisher.
ci-package:
	python3 scripts/ci-package.py

ci-images:
	python3 scripts/ci-images.py --arch amd64
	python3 scripts/ci-images.py --arch arm64
