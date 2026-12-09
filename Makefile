.PHONY: help install test syntax-check registry deploy
PYTHON ?= python
ANSIBLE_ARGS ?=
export ANSIBLE_CONFIG := $(CURDIR)/ansible.cfg

help:
	@echo "install       Install app/deployment dependencies into your active virtualenv"
	@echo "test          Test login, CSRF, persistence and OpenShift manifest guardrails"
	@echo "syntax-check  Validate the standalone Ansible playbook offline"
	@echo "registry      OPTIONAL cluster-wide registry bootstrap (10Gi PVC; asks ENABLE)"
	@echo "deploy        Build and deploy using infrastructure-managed Vault Secrets and PostgreSQL"

install:
	$(PYTHON) -m pip install -r requirements.txt -r requirements-deploy.txt
	SSL_CERT_FILE="$$($(PYTHON) -m certifi)" $(PYTHON) -m ansible.cli.galaxy collection install -r collections/requirements.yml

test:
	$(PYTHON) -m unittest discover -s tests -v
	$(PYTHON) -m ansible.cli.playbook -i localhost, tests/render.yml

syntax-check:
	$(PYTHON) -m ansible.cli.playbook -i localhost, deploy.yml --syntax-check
	$(PYTHON) -m ansible.cli.playbook -i localhost, registry.yml --syntax-check

registry:
	$(PYTHON) -m ansible.cli.playbook -i localhost, registry.yml $(ANSIBLE_ARGS)

deploy:
	$(PYTHON) -m ansible.cli.playbook -i localhost, deploy.yml $(ANSIBLE_ARGS)
