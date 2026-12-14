# HMT watcher: every command in one place. Run `make` to list them.
#
# Python runs from ./venv automatically; nothing to activate.
# The server is an ssh alias from ~/.ssh/config. Use another one per command:
#     make deploy HOST=oracle-arm

SHELL   := /bin/bash
# ssh alias of the server
HOST    ?= oracle-micro
# folder on the server, inside its home directory
APP_DIR ?= hmt-watcher

PY      := venv/bin/python
VENV_OK := venv/.installed

.DEFAULT_GOAL := help
.PHONY: help setup test-alert dump dump-all check loop reset discover \
        save deploy push-env pull-env status logs history remote-dump remote-test \
        pause resume uninstall

help: ## Show all commands
	@awk 'BEGIN {FS = ":.*## "} \
	  /^##@/ {printf "\n\033[1m%s\033[0m\n", substr($$0, 5)} \
	  /^[a-zA-Z_-]+:.*## / {printf "  \033[36mmake %-12s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo
	@echo "  Server commands use HOST=$(HOST). Another server: make status HOST=oracle-arm"

# Rebuilt automatically when requirements.txt changes.
$(VENV_OK): requirements.txt
	@test -x $(PY) || python3 -m venv venv
	@$(PY) -m pip install --quiet --upgrade pip
	@$(PY) -m pip install --quiet -r requirements.txt
	@touch $@
	@echo "Python environment ready (venv/)"

.env:
	@cp .env.example .env && chmod 600 .env
	@echo "Created .env from the template. Fill it in: open -t .env"

##@ This Mac
setup: $(VENV_OK) .env ## One-time setup: Python environment + .env

test-alert: $(VENV_OK) .env ## Send a test message to every alert channel
	@$(PY) checker.py --test-alert

dump: $(VENV_OK) .env ## Watches in stock now, and whether they match your filters
	@$(PY) checker.py --dump

dump-all: $(VENV_OK) .env ## Every watch on the site, in stock or not
	@$(PY) checker.py --dump --all

check: $(VENV_OK) .env ## Run one check now (alerts if something new came in)
	@$(PY) checker.py

loop: $(VENV_OK) .env ## Keep checking from this Mac; Ctrl+C stops (not while the server runs it)
	@$(PY) checker.py --loop

reset: $(VENV_OK) ## Forget this Mac's saved state
	@$(PY) checker.py --reset

discover: $(VENV_OK) ## Diagnose the site if checks break (first run downloads a browser, ~300 MB)
	@$(PY) -c "import playwright" 2>/dev/null || \
	  { $(PY) -m pip install --quiet playwright && $(PY) -m playwright install chromium; }
	@$(PY) discover.py

##@ GitHub backup
save: ## Commit and push everything: make save m="what changed"
	@if git ls-files --error-unmatch .env >/dev/null 2>&1; then \
	  echo "Stopped: .env is tracked by git. Run: git rm --cached .env"; exit 1; fi
	@git add -A
	@if git diff --cached --quiet; then echo "Nothing new to commit"; \
	  else git commit -q -m "$(or $(m),Update)" && echo "Committed: $(or $(m),Update)"; fi
	@git push -q && echo "Pushed to GitHub"

##@ Server
deploy: ## Install or update on the server: committed code + your .env
	@test -z "$$(git status --porcelain)" || \
	  { echo "Uncommitted changes. Run first: make save m=\"what changed\""; exit 1; }
	@git archive --format=tar HEAD | ssh $(HOST) 'mkdir -p ~/$(APP_DIR) && tar -xf - -C ~/$(APP_DIR)'
	@echo "Code copied to $(HOST):~/$(APP_DIR) ($$(git rev-parse --short HEAD))"
	@$(MAKE) --no-print-directory push-env
	@ssh -t $(HOST) 'cd ~/$(APP_DIR) && bash install.sh'

push-env: ## Copy this Mac's .env to the server (this Mac's copy is the master)
	@scp -q .env $(HOST):~/$(APP_DIR)/.env
	@ssh $(HOST) 'chmod 600 ~/$(APP_DIR)/.env'
	@echo ".env copied to $(HOST). Other settings apply on the next check; a new interval needs: make deploy"

pull-env: ## Restore .env from the server (on a new Mac, before make setup)
	@test ! -f .env || { echo ".env already exists here. Rename it first if you want the server's copy."; exit 1; }
	@scp -q $(HOST):~/$(APP_DIR)/.env .env && chmod 600 .env && echo ".env restored from $(HOST)"

status: ## Is it running? Next check time + recent log
	@ssh $(HOST) 'systemctl list-timers hmt-watcher.timer --no-pager | head -n 2; echo; \
	  tail -n 12 ~/$(APP_DIR)/logs/checker.log 2>/dev/null || echo "No log yet"'

logs: ## Follow the live log (Ctrl+C exits; the watcher keeps running)
	@ssh -t $(HOST) 'tail -n 30 -F ~/$(APP_DIR)/logs/checker.log'

history: ## When each watch came in / went out of stock
	@ssh $(HOST) 'f=~/$(APP_DIR)/logs/stock_history.csv; \
	  if [ -f $$f ]; then column -s, -t < $$f | tail -n 30; else echo "No stock changes recorded yet"; fi'

remote-dump: ## Watches in stock now, as seen from the server
	@ssh $(HOST) 'cd ~/$(APP_DIR) && venv/bin/python checker.py --dump'

remote-test: ## Send a test alert from the server
	@ssh $(HOST) 'cd ~/$(APP_DIR) && venv/bin/python checker.py --test-alert'

pause: ## Stop checking (everything stays installed)
	@ssh $(HOST) 'sudo systemctl stop hmt-watcher.timer' && echo "Paused on $(HOST)"

resume: ## Start checking again
	@ssh $(HOST) 'sudo systemctl start hmt-watcher.timer' && echo "Resumed on $(HOST)"

uninstall: ## Remove the service and its folder from the server
	@read -p "Remove hmt-watcher, its .env and logs from $(HOST)? [y/N] " a && [ "$$a" = y ] || { echo "Cancelled"; exit 1; }
	@ssh $(HOST) 'sudo systemctl disable --now hmt-watcher.timer 2>/dev/null; \
	  sudo rm -f /etc/systemd/system/hmt-watcher.service /etc/systemd/system/hmt-watcher.timer; \
	  sudo systemctl daemon-reload; rm -rf ~/$(APP_DIR)'
	@echo "Removed from $(HOST)"
