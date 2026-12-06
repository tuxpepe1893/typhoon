FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    TYPHOON_CONFIG_DIR=/data

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY typhoon/ typhoon/
RUN pip install --no-cache-dir '.[mcp]' \
    && groupadd --gid 10001 typhoon \
    && useradd --uid 10001 --gid 10001 --no-create-home typhoon \
    && install -d -m 0700 -o typhoon -g typhoon /data

USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "typhoon.mcp_server", "--transport", "streamable-http", "--host", "0.0.0.0"]
