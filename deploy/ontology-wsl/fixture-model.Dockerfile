ARG ONTOLOGY_VERSION=wsl-test-rc
FROM yunhezhiyuan-ontology-backend:${ONTOLOGY_VERSION}

ENV PYTHONPATH=/app:/app/ontology-tests
COPY --chmod=0644 fixture_model.py live_model.py fixtures.py /app/ontology-tests/
COPY --chmod=0644 fixtures/manifest.toml fixtures/*.pdf fixtures/*.owl fixtures/*.ttl /app/ontology-tests/fixtures/

USER 0:0
RUN chmod 0755 /app/ontology-tests /app/ontology-tests/fixtures
USER 10001:10001
CMD ["python", "-m", "uvicorn", "fixture_model:app", "--host", "0.0.0.0", "--port", "18081"]
