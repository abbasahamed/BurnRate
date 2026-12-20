# BurnRate sample inference (task 1.2): FastAPI model server with an inference_requests_total counter.
# Multi-arch (linux/amd64, linux/arm64): the base is a multi-arch index pinned by digest and
# every dependency is a hash-pinned wheel available for both architectures.
# Build context is workloads/:  docker build -f workloads/images/inference/Dockerfile workloads
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app \
    HOME=/tmp

WORKDIR /app
COPY images/inference/requirements.txt /tmp/requirements.txt
RUN pip install --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app

COPY mlwork /app/mlwork
COPY images/inference/app.py /app/app.py
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["uvicorn", "app:app_from_env", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
