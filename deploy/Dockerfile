FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 anvil \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin anvil

WORKDIR /app
COPY server /app/server
RUN pip install --no-cache-dir --no-deps /app/server \
    && rm -rf /app/server

USER 1000:1000
ENTRYPOINT ["anvil-agent-server"]
CMD ["agent", "run", "--config", "/etc/anvil-agent/agent.toml"]
