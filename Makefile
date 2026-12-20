# platform — one entry point for the checks CI runs. `make check` before a PR.
# Nothing here touches a host: terraform only ever applies from thebeast.
PYTHON ?= python3
SH_FILES := $(shell find terraform tools -name '*.sh' -not -path '*/.terraform/*')

.PHONY: check test shtest lint registry templates shellcheck compile tf-validate deploy-radio deploy-scanner help

help:
	@echo "make check           lint + shtest + test (what CI runs)"
	@echo "make test            pytest (unit tests, ~90 s)"
	@echo "make shtest          the tests/test_*.sh suites (watchdogs, r2-mode)"
	@echo "make registry        validate terraform/registry/*.json"
	@echo "make templates       static-check the provision-*.sh.tpl templates"
	@echo "make shellcheck      shellcheck the standalone *.sh files (errors only)"
	@echo "make compile         byte-compile every python file"
	@echo "make tf-validate     terraform validate (needs terraform; CI + thebeast)"
	@echo "make deploy-radio    deploy radio-compute app payload (.84) & restart UI"
	@echo "make deploy-scanner  deploy scanner-compute app payload (.83) & restart API"

check: lint shtest test

lint: registry templates shellcheck compile

registry:
	$(PYTHON) tools/validate_registry.py

templates:
	$(PYTHON) tools/check_templates.py --shellcheck

shellcheck:
	shellcheck -S error $(SH_FILES)

compile:
	$(PYTHON) -m compileall -q -x '/\.terraform/' terraform tools

test:
	$(PYTHON) -m pytest terraform tools -q -p no:cacheprovider

# The watchdog/coordinator suites are plain bash and are NOT collected by pytest.
shtest:
	@set -e; for t in terraform/modules/*/tests/test_*.sh; do \
	  printf '%s ... ' "$$t"; bash "$$t" >/tmp/shtest.$$$$.log 2>&1 \
	    && { tail -1 /tmp/shtest.$$$$.log; } \
	    || { echo FAILED; cat /tmp/shtest.$$$$.log; rm -f /tmp/shtest.$$$$.log; exit 1; }; \
	done; rm -f /tmp/shtest.$$$$.log

# No backend, no tfvars, no state: syntax + references only.
tf-validate:
	cd terraform && terraform init -backend=false -input=false >/dev/null && terraform validate

deploy-radio:
	bash tools/deploy-radio.sh

deploy-scanner:
	bash tools/deploy-scanner.sh
