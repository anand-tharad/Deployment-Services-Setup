# SPDX-License-Identifier: Apache-2.0
#
# The ASR gateway, containerized -- pure HTTP/WebSocket client, no GPU, no
# model, same profile as bridge/docker/Dockerfile. This is the ACTUAL
# production entry point (confirmed via asr_gateway/README.md: production
# traffic goes through this, not through bridge/).
#
#   docker build -f docker/Dockerfile -t gateway:latest ..
#   docker run --rm -p 9416:5020 \
#       --add-host host.docker.internal:host-gateway \
#       -e NEMOTRON_WS_URL=ws://host.docker.internal:9413/v1/realtime \
#       -e TRANSLATE_WS_URL=ws://host.docker.internal:9414/v1/translation \
#       -e TRANSLATE_HTTP_URL=http://host.docker.internal:9414/v1/translate \
#       gateway:latest
#
# /healthz (liveness only) vs /readyz (checks asr + nmt are reachable) is a
# real distinction gateway.py already makes -- HEALTHCHECK below targets
# /healthz deliberately: this container is fine even when asr/nmt are
# temporarily down, since gateway.py degrades gracefully around that rather
# than crashing. /readyz is for you to check by hand, not for Docker to
# restart the container over.

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY gateway.py /app/gateway.py
COPY --from=observability asr_observability.py /app/asr_observability.py
COPY --from=observability dss_logging.py /app/dss_logging.py

RUN useradd --uid 1000 --create-home --shell /bin/bash gateway \
    && mkdir -p /app/runtime/gateway \
    && chown -R 1000:1000 /app

ENV GATEWAY_HOST=0.0.0.0 \
    GATEWAY_PORT=5020 \
    PYTHONUNBUFFERED=1

USER 1000:1000

EXPOSE 5020

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${GATEWAY_PORT}/healthz" || exit 1

CMD ["python3", "gateway.py"]
