# syntax=docker/dockerfile:1
# One image for the API, MCP server, UI and the CLI (ingest, eval).
# Models are downloaded at build time; containers run with HF_HUB_OFFLINE=1.

# -- sample PDF/DOCX generation (build-only dependencies stay out of the final image)
FROM python:3.12-slim-bookworm AS samples
RUN pip install --no-cache-dir fpdf2==2.9.0 python-docx==1.2.0 pyyaml==6.0.4
WORKDIR /build
COPY scripts/prepare_sample_data.py scripts/
COPY sample_data sample_data
RUN python scripts/prepare_sample_data.py

# -- application image
FROM python:3.12-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /uvx /bin/

# libgl1/libglib2.0-0: OpenCV, used by Docling's layout pipeline.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/opt/hf \
    HF_HUB_DISABLE_XET=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    GRADIO_ANALYTICS_ENABLED=False \
    OC_CONFIG=/app/config/open_context.yaml

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --extra ml --no-install-project

COPY src ./src
COPY config ./config
COPY scripts ./scripts
COPY eval ./eval
COPY sample_data ./sample_data
COPY --from=samples /build/sample_data/docs ./sample_data/docs
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --extra ml

RUN python scripts/warm_models.py && chmod -R a+rX /opt/hf

# Unprivileged runtime user. It owns the sample docs only so ingest can reset
# their modification times (staleness is relative to "now", not build time).
RUN useradd --system --uid 10001 --no-create-home oc \
 && chown -R oc /app/sample_data/docs
USER oc
ENV HF_HUB_OFFLINE=1

EXPOSE 8000 8001 7860
CMD ["oc", "api", "--host", "0.0.0.0", "--port", "8000"]
