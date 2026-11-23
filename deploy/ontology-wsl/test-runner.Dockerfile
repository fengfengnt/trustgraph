ARG ONTOLOGY_VERSION=wsl-test-rc
FROM yunhezhiyuan-ontology-backend:${ONTOLOGY_VERSION} AS api

USER root
WORKDIR /app
COPY tests /app/tests
COPY backend /app/backend
COPY --chmod=0644 backend/test_env_init.py backend/test_env_state.sql /app/
RUN chmod -R a+rX /app/tests /app/backend
USER 10001:10001
ENTRYPOINT ["python", "-m", "tests.ontology.runner"]
CMD ["list"]

FROM api AS browser
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    fontconfig fonts-noto-cjk libasound2 libatk-bridge2.0-0 libatk1.0-0 libatspi2.0-0 \
    libcairo2 libcups2 libdbus-1-3 libdrm2 libexpat1 libgbm1 libglib2.0-0 libnspr4 libnss3 \
    libnss3-tools libpango-1.0-0 libudev1 libx11-6 libxcb1 libxcomposite1 libxdamage1 \
    libxext6 libxfixes3 libxkbcommon0 libxrandr2 unzip \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,source=chrome-linux64.zip,target=/tmp/chrome-linux64.zip,readonly \
    echo 'dba9cc838e1ce269c33ea68170881127bd15d078fc3ca5891c90802819a4d7c7  /tmp/chrome-linux64.zip' | sha256sum -c - \
    && unzip -q /tmp/chrome-linux64.zip -d /opt \
    && mv /opt/chrome-linux64 /opt/chrome \
    && /opt/chrome/chrome --version
USER 10001:10001
