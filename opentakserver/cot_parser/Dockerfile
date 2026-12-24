FROM python:3.13

RUN addgroup --gid 1024 ots
RUN adduser --home /app --disabled-password --gecos "" --force-badname --gid 1024 ots

WORKDIR /app/opentakserver

COPY . /app/

RUN chown -R ots:ots /app

RUN python -m venv /app/venv
ENV PATH="/app/venv/bin:$PATH"

RUN pip install git+https://github.com/brian7704/OpenTAKServer.git
# Decodes Meshtastic TAK V2 (ATAK_PLUGIN_V2) packets. Not on PyPI, so it can't be a regular dependency.
RUN pip install https://github.com/meshtastic/TAKPacket-SDK/releases/download/v0.11.0/meshtastic_tak-0.11.0-py3-none-any.whl

USER ots

ENTRYPOINT ["/app/venv/bin/cot_parser"]

# Flask will stop gracefully on SIGINT (Ctrl-C).
# Docker compose tries to stop processes using SIGTERM by default, then sends SIGKILL after a delay if the process doesn't stop.
STOPSIGNAL SIGINT