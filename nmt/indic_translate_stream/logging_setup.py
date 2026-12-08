# SPDX-License-Identifier: Apache-2.0
"""Structured logging, matching the ASR deployment's conventions.

Plain lines for a terminal, JSON when something is collecting them. Timing
numbers go in the log record, not into the message text, so a latency
regression is greppable rather than something you read off a wall of prose.
"""

from __future__ import annotations

import json
import logging
import sys
import time


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "logger": record.name,
        }
        observation = getattr(record, "observation", None)
        if observation is None:
            payload["message"] = record.getMessage()
        else:
            payload.update(observation)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure(level: str = "INFO", json_logs: bool = False) -> None:
    handler = logging.StreamHandler(sys.stderr)
    if json_logs:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)-7s %(name)s  %(message)s",
                datefmt="%H:%M:%S",
            )
        )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # Uvicorn's own access log is noisier than the per-session lines here.
    logging.getLogger("uvicorn.access").disabled = True


def elapsed_ms(since: float) -> float:
    return round((time.monotonic() - since) * 1000.0, 2)
