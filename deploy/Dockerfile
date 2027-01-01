# The Metricist server and CLI. Build from the repository root:
#   docker build -f deploy/Dockerfile -t metricist .

FROM python:3.14.10-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS build
RUN pip install --no-cache-dir uv==0.13.13
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
# The virtual environment is built where it runs, so its scripts' paths hold.
WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY backend/src ./src
COPY README.md LICENSE NOTICE ./
RUN uv sync --locked --no-dev --no-editable

FROM python:3.14.10-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604
RUN useradd --system --create-home --uid 10001 metricist \
    && mkdir /data && chown metricist /data
COPY --from=build /app/.venv /app/.venv
COPY examples/catalog.example.yaml /app/examples/catalog.example.yaml
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER metricist
WORKDIR /data
EXPOSE 8000
ENTRYPOINT ["metricist"]
CMD ["serve", "--host", "0.0.0.0"]
