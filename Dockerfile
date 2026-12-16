FROM python:3.13-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ffmpeg libpq5 openssl \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 1024 ots \
    && useradd --uid 1024 --gid ots --create-home --home-dir /app ots \
    && install -d -o ots -g ots /app/ots /app/ots/mediamtx /app/ots/mediamtx/recordings
RUN python -m pip install --no-cache-dir poetry==2.5.2 \
    && python -m venv /opt/ots
WORKDIR /src
COPY pyproject.toml poetry.lock ./
ENV VIRTUAL_ENV=/opt/ots PATH="/opt/ots/bin:$PATH"
RUN poetry install --only main --no-root --no-interaction
COPY README.md LICENSE ./
COPY opentakserver ./opentakserver
ARG OTS_VERSION
RUN pybabel compile -d opentakserver/translations \
    && POETRY_DYNAMIC_VERSIONING_BYPASS="$OTS_VERSION" \
       python -m pip install --no-build-isolation --no-deps .
USER ots
WORKDIR /app
ENTRYPOINT ["opentakserver"]
