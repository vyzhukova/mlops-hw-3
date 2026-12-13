.PHONY: up health seed test eval load down clean
up:
	powershell -NoProfile -ExecutionPolicy Bypass -File run_local.ps1
health:
	python tools/health.py
seed:
	python -c "import app; app.seed(); print('seeded')"
	docker compose -f compose.yaml -p mlops-hw-3 up -d qdrant
	python tools/index_vectors.py
	python tools/rebuild_memory_index.py
test:
	python -m unittest discover -s tests -v
eval:
	python tools/evaluate.py --config $(if $(CONFIG),$(CONFIG),baseline)
load:
	python tools/load.py --config $(if $(CONFIG),$(CONFIG),baseline) --concurrency $(if $(CONCURRENCY),$(CONCURRENCY),4)
down:
	docker compose -f compose.yaml -p mlops-hw-3 stop qdrant
	python tools/stop.py
clean:
	python tools/clean.py
