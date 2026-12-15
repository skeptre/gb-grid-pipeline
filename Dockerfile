# The pipeline as a container image: the same code and locked dependencies
# that run in GitHub Actions, for running anywhere else (a laptop, a VM,
# Azure Container Apps Jobs).
#
#   docker build -t gb-grid-pipeline .
#   docker run --rm --env-file .env.azure -e GRIDPIPE_STORE=local \
#       -v "$PWD/data:/app/data" gb-grid-pipeline run
#
# GRIDPIPE_STORE=local: a container cannot use your `az login`, so the raw
# files go to ./data and not to Azure Blob Storage. On Linux ./data must be
# writable by this image's user (uid 10001).
FROM python:3.11-slim

# uv, pinned to the version that wrote uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app

# Dependencies first, so code changes do not reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

COPY dbt ./dbt

# Run as a normal user. dbt writes its target/ and logs/ folders here.
RUN useradd --create-home --uid 10001 grid && chown -R grid /app
USER grid

ENV PATH=/opt/venv/bin:$PATH \
    DBT_PROJECT_DIR=/app/dbt \
    DBT_PROFILES_DIR=/app/dbt \
    GRIDPIPE_DATA_DIR=/app/data

ENTRYPOINT ["gridpipe"]
CMD ["--help"]
