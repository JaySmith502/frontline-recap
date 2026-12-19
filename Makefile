.PHONY: up down test lint format migrate seed simulate

up:
	docker compose up --build -d --wait

down:
	docker compose down

# The worker is stopped while tests run, so queue tests can claim without racing it.
test:
	docker compose stop worker
	docker compose run --rm --build api pytest; status=$$?; docker compose start worker; exit $$status

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright

format:
	uv run ruff check --fix .
	uv run ruff format .

migrate:
	docker compose run --rm api alembic upgrade head

seed:
	docker compose run --rm api recap seed

simulate:
	docker compose run --rm api recap simulate inbound
	docker compose run --rm api recap simulate call
