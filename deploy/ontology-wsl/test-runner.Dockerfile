ARG ONTOLOGY_VERSION=wsl-test-rc
FROM yunhezhiyuan-ontology-backend:${ONTOLOGY_VERSION}

WORKDIR /app
COPY tests /app/tests
COPY backend /app/backend
COPY backend/test_env_init.py backend/test_env_state.sql /app/
ENTRYPOINT ["python", "-m", "tests.ontology.runner"]
CMD ["list"]
