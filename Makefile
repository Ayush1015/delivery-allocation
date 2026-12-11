.PHONY: install test bench api seed clean

install:
	pip install -r requirements-dev.txt

test:
	cd backend && pytest -q

seed:
	cd backend && python -m app.seed

api:
	cd backend && uvicorn app.main:app --reload

bench:
	python bench/simulate.py --partners 10000 --orders 1500 --label p10k
	python bench/report.py

clean:
	find . -name __pycache__ -prune -exec rm -rf {} +
	rm -rf frontend/dist
