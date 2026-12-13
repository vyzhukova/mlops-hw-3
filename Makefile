.PHONY: up health seed unit test regression release-check eval compare load down clean
up:
	powershell -NoProfile -ExecutionPolicy Bypass -File run_local.ps1
health:
	python tools/health.py
seed:
	docker compose -f compose.yaml -p mlops-hw-3 up -d --build --wait app trace-viewer
	docker compose -f compose.yaml -p mlops-hw-3 exec -T app python -c "import app; app.seed(); print('seeded PostgreSQL fixtures')"
	docker compose -f compose.yaml -p mlops-hw-3 exec -T app python tools/index_vectors.py
	docker compose -f compose.yaml -p mlops-hw-3 exec -T app python tools/rebuild_memory_index.py
unit:
	python -m unittest discover -s tests -p test_runtime.py -v
	python -m unittest discover -s tests -p test_rag.py -v
test:
	docker compose -f compose.yaml -p mlops-hw-3 up -d --wait postgres
	python -m unittest discover -s tests -v
regression: unit
	python tools/validate_data.py
	docker compose -f compose.yaml -p mlops-hw-3 up -d --wait postgres
	python -m unittest discover -s tests -p test_app.py -v
release-check:
	python tools/release_check.py
eval:
	python tools/evaluate.py --config $(if $(CONFIG),$(CONFIG),baseline) --split $(if $(SPLIT),$(SPLIT),eval)
compare:
	python tools/compare_eval.py --split $(if $(SPLIT),$(SPLIT),eval)
load:
	python tools/load.py --config $(if $(CONFIG),$(CONFIG),baseline) --concurrency $(if $(CONCURRENCY),$(CONCURRENCY),4) --count $(if $(COUNT),$(COUNT),30) --warmup $(if $(WARMUP),$(WARMUP),2)
down:
	docker compose -f compose.yaml -p mlops-hw-3 stop qdrant postgres domain-api ollama app trace-viewer
	python tools/stop.py
clean:
	python tools/clean.py
	docker compose -f compose.yaml -p mlops-hw-3 down -v --remove-orphans
