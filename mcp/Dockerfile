# Raven's MCP server over Streamable HTTP, for Open WebUI inside the cluster.
# Every request needs Authorization: Bearer $RAVEN_MCP_TOKEN.
FROM python:3.13-alpine

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN apk upgrade --no-cache \
    && pip install --no-cache-dir . \
    && pip uninstall -y -q pip \
    && adduser -D -u 1000 raven

USER 1000
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1
EXPOSE 8000
CMD ["raven-ledger-mcp-http"]
