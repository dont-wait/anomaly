BASE_URL ?= http://localhost:8080
ADMIN_CCCD ?= 001234567890
ADMIN_PASSWORD ?= admin123
LOAN_CUSTOMER_CCCD ?= 079123456789
LOAN_CUSTOMER_PASSWORD ?= DemoLocal@123

ifeq ($(OS),Windows_NT)
MIGRATE_CMD := powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/windows/migrate.ps1
else
MIGRATE_CMD := go run ./cmd/migrate
endif

.PHONY: help start-app start-worker start-notifier start-loan-reminder start-relay start-api seed seed-anomaly-data seed-paysim-demo add-money migrate migrate-up migrate-up-one migrate-new migrate-version migrate-status migrate-down test test-api test-account-e2e

start-app:
	docker compose --profile app up --build

help:
	@echo "Usage: make <target> [BASE_URL=http://localhost:8080]"
	@echo ""
	@echo "  help              Show available commands"
	@echo "  start-app         Build and start the Docker Compose app profile"
	@echo "  start-worker      Project the banking stream into MongoDB"
	@echo "  start-notifier    Turn banking stream events into notifications"
	@echo "  start-loan-reminder Loan repayment reminders (dry-run unless LOAN_REMINDER_NOTIFICATIONS_ENABLED=true)"
	@echo "  start-relay       Publish EventStoreDB events to Kafka"
	@echo "  import-bank       Offline import of legacy EventStore account streams"
	@echo "  import-mongo-bank  Offline adoption of audited direct-Mongo MVP data"
	@echo "  test-transaction-e2e  Run isolated MongoDB/EventStoreDB E2E"
	@echo "  test-loan-e2e     Run loan HTTP lifecycle E2E with isolated MongoDB/EventStoreDB/RustFS"
	@echo "  test-loan-api     Run loan Hurl tests against BASE_URL (verified customer/admin required)"
	@echo "  test-loan-hurl-e2e  Run loan E2E plus Hurl against isolated containers"
	@echo "  start-api         Run API development"
	@echo "  seed              Run all registered development seeders"
	@echo "  seed-anomaly-data Import the generated A-F anomaly fixture into EventStoreDB"
	@echo "  seed-paysim-demo  Generate and import the PaySim demo accounts (known and new receiver) into EventStoreDB"
	@echo "  add-money         Add AMOUNT to an account: make add-money ACCOUNT_NO=<no_account> AMOUNT=<amount>"
	@echo "  migrate           Alias for migrate-up"
	@echo "  migrate-up        Apply all pending migrations"
	@echo "  migrate-up-one    Apply the next pending migration"
	@echo "  migrate-new       Create the next up/down migration files: make migrate-new NAME=<name>"
	@echo "  migrate-version   Show migration version and dirty state"
	@echo "  migrate-status    List applied, pending, or dirty migrations"
	@echo "  migrate-down      Roll back the latest migration"
	@echo "  test              Run Go tests"
	@echo "  test-api          Run Hurl API tests against BASE_URL"
	@echo "  test-account-e2e  Run the concurrent registration E2E test"

migrate: migrate-up

migrate-up:
	$(MIGRATE_CMD) up

migrate-up-one:
	$(MIGRATE_CMD) up-by-one

# Pass NAME through the environment so the shell never re-parses it.
migrate-new:
	$(if $(strip $(MIGRATION_NAME)),,$(error Usage: make migrate-new NAME=<name>))
	$(MIGRATE_CMD) new "$$MIGRATION_NAME"

migrate-version:
	$(MIGRATE_CMD) version

migrate-status:
	$(MIGRATE_CMD) status

migrate-down:
	$(MIGRATE_CMD) down

test:
	go test -count=1 ./...

test-api:
	hurl --test --variable base_url="$(BASE_URL)" --variable cccd="$$(date +%s%N | cut -c1-12)" --variable admin_cccd="$(ADMIN_CCCD)" --variable admin_password="$(ADMIN_PASSWORD)" tests/api/*.hurl

test-account-e2e:
	go test -tags=e2e -count=1 -run '^TestConcurrentRegistrationPersistsOneAccountWithoutEventStore$$' ./cmd/api

start-worker:
	go run ./cmd/projector

start-notifier:
	go run ./cmd/notifier

start-loan-reminder:
	go run ./cmd/loan-reminder

start-relay:
	go run ./cmd/relay

start-api:
	go run ./cmd/api

seed:
	go run ./cmd/seed

seed-anomaly-data:
	go run ./cmd/seed-anomaly-data

# Needs the compose stack (EventStoreDB, Mongo) running. Development only.
seed-paysim-demo:
	python3 ../tools/test-data/generate_paysim_demo.py --output ../tools/test-data/output/paysim-demo.json
	APP_ENV=development SEED_DEMO_ENABLED=true SEED_ANOMALY_ALLOW_TARGET=true go run ./cmd/seed-anomaly-data -file ../tools/test-data/output/paysim-demo.json -manifest ../tools/test-data/output/paysim-demo.imported.json

add-money:
	go run ./cmd/add-money -account-no "$(ACCOUNT_NO)" -amount "$(AMOUNT)"

.PHONY: import-bank import-mongo-bank test-transaction-e2e

import-bank:
	go run ./cmd/import-bank -offline

# Adopt audited direct-Mongo MVP data only with all writers/projectors stopped.
import-mongo-bank:
	go run ./cmd/import-bank -offline -source mongo

test-transaction-e2e:
	go test -tags=e2e -count=1 -timeout=6m -run '^TestBankEventSourcing$$' ./internal/infrastructure/eventstore

.PHONY: test-notification-e2e test-notification-api
test-notification-api:
	@hurl --test --variable base_url="$(BASE_URL)" --variable 'customer_cccd="$(LOAN_CUSTOMER_CCCD)"' --secret customer_password="$(LOAN_CUSTOMER_PASSWORD)" tests/api/notifications/*.hurl

test-notification-e2e:
	go test -tags=e2e -count=1 -timeout=5m -run '^TestNotificationRepositoryWithMongo$$' ./internal/infrastructure/mongo

.PHONY: test-loan-e2e

test-loan-e2e:
	go test -tags=e2e -count=1 -timeout=7m -run '^TestPersonalLoanHTTPE2E$$' -v ./internal/infrastructure/eventstore

.PHONY: test-loan-api test-loan-hurl-e2e

# Quotes inside the Hurl value preserve leading zeroes in CCCD identifiers.
test-loan-api:
	@hurl --test --variable base_url="$(BASE_URL)" --variable 'customer_cccd="$(LOAN_CUSTOMER_CCCD)"' --secret customer_password="$(LOAN_CUSTOMER_PASSWORD)" --variable 'admin_cccd="$(ADMIN_CCCD)"' --secret admin_password="$(ADMIN_PASSWORD)" tests/api/loans/*.hurl

test-loan-hurl-e2e:
	LOAN_HURL_E2E=1 go test -tags=e2e -count=1 -timeout=7m -run '^TestPersonalLoanHTTPE2E$$' -v ./internal/infrastructure/eventstore
