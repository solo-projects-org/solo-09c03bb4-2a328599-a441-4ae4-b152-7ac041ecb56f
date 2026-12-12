.PHONY: test run compose-up compose-down

PYTHON ?= python3

test:
	PYTHONPATH=app $(PYTHON) -W error::ResourceWarning \
		-m unittest discover -s tests -v

run:
	PYTHONPATH=app RLE_DATA_DIR=$${RLE_DATA_DIR:-./data} $(PYTHON) -m rleservice

compose-up:
	docker compose up --build

compose-down:
	docker compose down
