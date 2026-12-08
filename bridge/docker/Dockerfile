# SPDX-License-Identifier: Apache-2.0
#
# The bridge alone -- no GPU, no model, pure HTTP/WebSocket relay. This is
# indic-translate-stream/docker/Dockerfile with the translation-service half
# of its two-process entrypoint removed: that half now lives in nmt/, in its
# own container, reached over the network rather than started in-process
# here.
#
#   docker build -f docker/Dockerfile -t bridge:latest ..
#   docker run --rm -p 9415:8200 \
#       --add-host host.docker.internal:host-gateway \
#       -e TRANSLATE_ORCHESTRATOR_ASR_URL=ws://host.docker.internal:9413/v1/realtime \
#       -e TRANSLATE_ORCHESTRATOR_TRANSLATION_URL=ws://host.docker.internal:9414/v1/translation \
#       bridge:latest
#
# Then: curl http://127.0.0.1:9415/health
#
# No readiness chain to write, unlike asr/ and nmt/: this process doesn't
# load anything at startup, and orchestrator/app.py already degrades
# gracefully when the ASR or the translation service isn't reachable yet
# (degrade_without_translation) -- that's a property of the app, not
# something this Dockerfile needs to reproduce.

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY indic_translate_stream/ /app/indic_translate_stream/
COPY --from=observability asr_observability.py /app/asr_observability.py

RUN useradd --uid 1000 --create-home --shell /bin/bash bridge \
    && mkdir -p /app/logs \
    && chown -R 1000:1000 /app

# host.docker.internal is how this reaches asr/'s and nmt/'s published
# ports -- both are separate containers/compose projects, not something this
# one depends on at build time. No defaults for either URL: same
# "fail loudly, don't bake in an address" rule asr/ and nmt/ both follow --
# except here it's a soft failure (degrade_without_translation), reported
# through /health rather than a crash.
ENV TRANSLATE_ORCHESTRATOR_HOST=0.0.0.0 \
    TRANSLATE_ORCHESTRATOR_PORT=8200 \
    PYTHONUNBUFFERED=1

USER 1000:1000

EXPOSE 8200

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${TRANSLATE_ORCHESTRATOR_PORT}/health" || exit 1

CMD ["python3", "-m", "indic_translate_stream.orchestrator.app"]
