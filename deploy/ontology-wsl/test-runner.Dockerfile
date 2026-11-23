ARG ONTOLOGY_VERSION=wsl-test-rc
ARG ONTOLOGY_BROWSER_RUNTIME=browser-deps
FROM yunhezhiyuan-ontology-backend:${ONTOLOGY_VERSION} AS runner-base
WORKDIR /app
ENTRYPOINT ["python", "-m", "tests.ontology.runner"]
CMD ["list"]

FROM runner-base AS api
USER root
COPY tests /app/tests
COPY backend /app/backend
COPY --chmod=0644 backend/test_env_init.py backend/test_env_state.sql /app/
RUN chmod -R a+rX /app/tests /app/backend
USER 10001:10001

FROM runner-base AS browser-deps
USER root
RUN apt_get() { apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 "$@"; } \
    && apt_get update -o APT::Update::Error-Mode=any \
    && apt_get install -y --no-install-recommends \
    fontconfig fonts-noto-cjk libasound2 libatk-bridge2.0-0 libatk1.0-0 libatspi2.0-0 \
    libcairo2 libcups2 libdbus-1-3 libdrm2 libexpat1 libgbm1 libglib2.0-0 libnspr4 libnss3 \
    libnss3-tools libpango-1.0-0 libudev1 libx11-6 libxcb1 libxcomposite1 libxdamage1 \
    libxext6 libxfixes3 libxkbcommon0 libxrandr2 unzip \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,source=chrome-linux64.zip,target=/tmp/chrome-linux64.zip,readonly \
    echo 'dba9cc838e1ce269c33ea68170881127bd15d078fc3ca5891c90802819a4d7c7  /tmp/chrome-linux64.zip' | sha256sum -c - \
    && unzip -q /tmp/chrome-linux64.zip -d /opt \
    && mv /opt/chrome-linux64 /opt/chrome

FROM ${ONTOLOGY_BROWSER_RUNTIME} AS browser
WORKDIR /app
RUN /opt/chrome/chrome --version | grep -Eq ' 158\.0\.8127\.36[[:space:]]*$' \
    && command -v certutil
COPY --from=api /app/tests /app/tests
COPY --from=api /app/backend /app/backend
COPY --from=api /app/test_env_init.py /app/test_env_state.sql /app/
USER 10001:10001
ENTRYPOINT ["python", "-m", "tests.ontology.runner"]
CMD ["list"]
