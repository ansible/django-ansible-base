SHELL=/bin/bash

# Prefer python 3.12 but take python3 if 3.12 is not installed
PYTHON := $(notdir $(shell for i in python3.12 python3; do command -v $$i; done|sed 1q))
CHECK_SYNTAX_FILES ?= .
RM ?= /bin/rm
UID := $(shell id -u)
TOX_ARGS ?= ""
COMPOSE_OPTS ?=
COMPOSE_UP_OPTS ?=
DOCKER_COMPOSE ?= docker compose

.PHONY: PYTHON_VERSION clean build\
	check lint check_black check_flake8 check_isort check_mypy git_hooks_config postgres

PYTHON_VERSION:
	@echo "$(subst python,,$(PYTHON))"

## Set the local git configuration(specific to this repo) to look for hooks in .githooks folder
git_hooks_config:
	git config --local core.hooksPath .githooks

## Zero out all of the temp and build files
clean:
	@-find . -type f -regex ".*\.py[co]$$" -print0 | xargs -0 $(RM) -f
	@-find . -type d -name "__pycache__" -print0 \
			 -o -type d -name ".pytest_cache" -print0 | xargs -0 $(RM) -rf

# Test targets
# -------------------------------------

## Run test suite
check:
	tox

## Run linters (and modify files if necessary)
lint:
	tox -m lint

## Run black syntax check
check_black:
	tox -e black -- --check $(CHECK_SYNTAX_FILES)

## Run flake8 syntax check
check_flake8:
	tox -e flake8 -- $(CHECK_SYNTAX_FILES)

## Run isort syntax check
check_isort:
	tox -e isort -- --check $(CHECK_SYNTAX_FILES)

## Run mypy type checking
check_mypy:
	tox -e mypy


## Starts a postgres container in the background if one is not running
# Options:
#  -d, --detach: run the container in background
#  --quiet-pull: suppress pull progress, mainly to condense output in CI
#  --wait: wait for the image's PostgreSQL health check before returning
postgres:
	$(DOCKER_COMPOSE) up -d --wait --wait-timeout 60 postgres --quiet-pull

## Stops the postgres container started with 'make postgres'
stop-postgres:
	echo "Killing dab_postgres container"
	$(DOCKER_COMPOSE) rm -fsv postgres

## Starts an MS SQL Server container in the background if one is not running
# MS SQL Server 2025 Developer Edition for MS SQL support
# Options:
#  -d, --detach: run the container in background
#  -q, --quiet: Suppress the pull output
# Container: dab_mssql, Port: 55433, SA password: YourStrong!Passw0rd
mssql:
	@if docker ps -q -f name=dab_mssql | grep -q .; then \
		echo "dab_mssql container is already running"; \
	elif docker ps -aq -f name=dab_mssql | grep -q .; then \
		echo "Starting existing dab_mssql container"; \
		docker start dab_mssql; \
	else \
		echo "Creating new dab_mssql container"; \
		$(DOCKER_COMPOSE) -f docker-compose.mssql.yml up -d mssql --quiet-pull; \
	fi
	@echo "Waiting for SQL Server to be healthy..."
	@timeout 60 bash -c 'until docker exec dab_mssql /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -P "YourStrong!Passw0rd" -C -Q "SELECT 1" -b > /dev/null 2>&1; do sleep 1; done' && echo "✓ SQL Server is ready"
	@echo "Creating or validating dab_db collation..."
	@docker exec dab_mssql /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -P "YourStrong!Passw0rd" -C -Q "IF DB_ID(N'dab_db') IS NULL CREATE DATABASE dab_db COLLATE Latin1_General_100_CS_AS; IF CONVERT(NVARCHAR(128), SERVERPROPERTY('Collation')) <> N'Latin1_General_100_CS_AS' RAISERROR(N'SQL Server has the wrong collation; run make stop-mssql and recreate the local container.', 16, 1); IF CONVERT(NVARCHAR(128), DATABASEPROPERTYEX(N'dab_db', N'Collation')) <> N'Latin1_General_100_CS_AS' RAISERROR(N'dab_db has the wrong collation; run make stop-mssql to recreate the local database.', 16, 1);" -b && echo "✓ dab_db collation is ready"

## Stops the MS SQL Server container and removes data volume (fresh DB on next start)
stop-mssql:
	echo "Stopping dab_mssql container and removing data volume"
	$(DOCKER_COMPOSE) -f docker-compose.mssql.yml down -v

## Regenerate the committed OpenAPI spec (openapi.yaml) from code
genschema:
	PYTHONHASHSEED=0 $(PYTHON) tools/scripts/genschema.py

# Build targets
# --------------------------------------

# Build the library into /dist
build: git_hooks_config
	python -m build .


# HELP related targets
# --------------------------------------

HELP_FILTER=.PHONY

## Display help targets
help:
	@printf "Available targets:\n"
	@$(MAKE) -s help/generate | grep -vE "\w($(HELP_FILTER))"


## Display help for all targets
help/all:
	@printf "Available targets:\n"
	@$(MAKE) -s help/generate

## Generate help output from MAKEFILE_LIST
help/generate:
	@awk '/^[-a-zA-Z_0-9%:\\\.\/]+:/ { \
		helpMessage = match(lastLine, /^## (.*)/); \
		if (helpMessage) { \
			helpCommand = $$1; \
			helpMessage = substr(lastLine, RSTART + 3, RLENGTH); \
			gsub("\\\\", "", helpCommand); \
			gsub(":+$$", "", helpCommand); \
			printf "  \x1b[32;01m%-35s\x1b[0m %s\n", helpCommand, helpMessage; \
		} else { \
			helpCommand = $$1; \
			gsub("\\\\", "", helpCommand); \
			gsub(":+$$", "", helpCommand); \
			printf "  \x1b[32;01m%-35s\x1b[0m %s\n", helpCommand, "No help available"; \
		} \
	} \
	{ lastLine = $$0 }' $(MAKEFILE_LIST) | sort -u
	@printf "\n"
