# UNTESTED: Docker was not available in the authoring environment (see docs/DEPLOYMENT.md "What was and was not verified"). The CI job `compose-smoke` builds and runs it.
# One image, four roles (API, worker, scheduler, notifier): the command decides. Tested Python is 3.15 (override with --build-arg PYTHON_VERSION=...).
# syntax=docker/dockerfile:1
ARG PYTHON_VERSION=3.15

FROM python:${PYTHON_VERSION}-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY requirements.txt requirements.lock ./
# requirements.lock pins the versions the test suite ran against (constraints, not a resolver: pip still adds anything platform-specific)
RUN python -m venv /opt/venv && /opt/venv/bin/pip install -r requirements.txt -c requirements.lock

FROM python:${PYTHON_VERSION}-slim
# unixODBC: the ODBC driver manager pyodbc needs. Vendor ODBC drivers (e.g. Microsoft ODBC Driver 18 for SQL Server, IBM DB2) are NOT included: their licences
# must be accepted by you; add them in a derived image (see docs/DATABASE.md).
RUN apt-get update && apt-get install -y --no-install-recommends unixodbc && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH=/opt/venv/bin:$PATH UDI_ARTIFACT_DIR=/data/artifacts UDI_TMP_DIR=/tmp
RUN useradd --system --uid 10001 --no-create-home udi \
    && mkdir -p /data/artifacts && chown 10001:10001 /data/artifacts   # a NEW named volume mounted here inherits this ownership
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY udi ./udi
COPY alembic ./alembic
COPY alembic.ini ./
USER 10001
EXPOSE 8000
# Defaults to the API. `--proxy-headers` makes the client address come from X-Forwarded-For, but ONLY from the addresses in FORWARDED_ALLOW_IPS (set it to your proxy).
CMD ["sh", "-c", "exec uvicorn udi.api.main:app --host 0.0.0.0 --port 8000 --workers ${UDI_API_PROCESSES:-2} --proxy-headers --no-server-header"]
