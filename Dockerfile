FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/nimbus
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py agent_tools.py chat_runtime.py model.py rag.py domain_service.py container_start.py ./
COPY config ./config
COPY data/knowledge.jsonl data/service_state.json data/cases_dev.jsonl data/cases_eval.jsonl data/cases_custom.jsonl ./data/
COPY tools/ensure_ollama_models.py tools/index_vectors.py tools/rebuild_memory_index.py \
     tools/evaluate.py tools/load.py tools/compare_eval.py tools/verify_doc_update.py ./tools/
RUN mkdir -p /srv/nimbus/reports/results
EXPOSE 8000
CMD ["python", "container_start.py"]
