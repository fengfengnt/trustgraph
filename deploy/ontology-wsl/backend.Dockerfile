FROM python:3.12-slim-bookworm

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.lock /app/
RUN --mount=type=bind,source=wheels,target=/wheels,readonly \
    pip install --disable-pip-version-check --no-cache-dir --no-index --find-links=/wheels --require-hashes -r requirements.lock
COPY --chmod=0644 auth.py create_user.py main.py schema.sql templates.py trustgraph_client.py document_jobs.py document_worker.py facts_search.py tbox_imports.py document_search.py graph_index.py graph_queries.py test_env_config.py /app/
COPY --chmod=0644 tbox_documents.py tbox_extraction.py tbox_terms.py /app/

USER 10001:10001
CMD ["python", "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "18090", "--ws", "none", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1"]
