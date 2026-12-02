# Stage 1: Build Litestream v0.5.17 with GCS context cancellation fix (upstream PR #1520)
FROM golang:1.24-bookworm AS litestream-builder
RUN git clone --depth 1 --branch v0.5.17 https://github.com/benbjohnson/litestream /src \
 && cd /src \
 && sed -i 's/db.Replica.Client.Init(initCtx)/db.Replica.Client.Init(s.ctx)/' store.go \
 && GOTOOLCHAIN=auto go build -ldflags "-X main.Version=0.5.17" -o /litestream ./cmd/litestream

FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    HOST=0.0.0.0 \
    DATA_DIR=/tmp/textback-data \
    ENABLE_PYTHON_REPLICA=false

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata ca-certificates curl \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /tmp/textback-data

# Copy patched Litestream v0.5.17 binary
COPY --from=litestream-builder /litestream /usr/local/bin/litestream

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN cp litestream.yml /etc/litestream.yml 2>/dev/null || true \
 && chmod +x /app/run.sh 2>/dev/null || true

EXPOSE 8080

CMD ["/bin/sh", "/app/run.sh"]
