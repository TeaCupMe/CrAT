FROM python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70
RUN python -m pip install --no-cache-dir --only-binary=:all: --no-deps uv==0.12.23
ENV UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY apps/server apps/server
COPY apps/runner apps/runner
COPY packages packages
RUN uv sync --locked --no-dev --all-packages --no-editable
COPY examples/profiles examples/profiles
COPY examples/scenarios examples/scenarios
COPY examples/rubrics examples/rubrics
ENV PATH="/app/.venv/bin:${PATH}"
RUN install -d -m 0700 -o 10001 -g 10001 /var/lib/crat/artifacts
RUN install -d -m 0750 -o 10001 -g 33 /var/lib/crat/exchange
RUN install -d -m 0700 -o 10001 -g 10001 /var/lib/crat/runner
USER 10001:10001
CMD ["uvicorn", "crat_server.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
