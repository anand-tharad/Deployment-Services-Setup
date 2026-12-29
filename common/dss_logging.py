# SPDX-License-Identifier: Apache-2.0
"""One log format for the gateway, ASR and translation services (see common/README.md).

Every line is JSON with the same leading fields, timestamps in IST. Two daily files per
process in LOG_DIR (/app/logs), gzipped when the IST day changes and never deleted:
  <service>-YYYY-MM-DD.jsonl         main: sessions, changed partials, finals, errors
  <service>-trace-YYYY-MM-DD.jsonl   everything, including full messages
The console (docker logs) shows the main lines.
"""

import gzip
import json
import logging
import os
import shutil
import sys
import threading
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30), "IST")
FIELDS = ("ts", "level", "service", "event", "assessment_id", "assessment_utterance", "session_id",
          "utterance_id", "language", "request_id", "t")
_context = ContextVar("dss_log_context", default={})
_service = "unknown"


def bind(**fields):
    """Session fields for every later line of this task (and tasks it starts)."""
    if isinstance(fields.get("assessment_utterance"), str) and fields["assessment_utterance"].isdigit():
        fields["assessment_utterance"] = int(fields["assessment_utterance"])  # from a header
    _context.set({**_context.get(), **{k: v for k, v in fields.items() if v is not None}})


def context():
    return dict(_context.get())


def now():
    return datetime.now(IST)


def record(event, level="INFO", **fields):
    """A log line as a dict, in field order (also used for lines that do not go through logging)."""
    out = {key: None for key in FIELDS}
    out.update(ts=now().isoformat(timespec="milliseconds"), level=level, service=_service, event=event)
    out.update(_context.get())
    out.update({k: v for k, v in fields.items() if k != "ts" or v is not None})
    return out


class _Formatter(logging.Formatter):
    def format(self, rec):
        obs = getattr(rec, "observation", None)
        if obs is not None:
            fields = dict(obs)
            event = fields.pop("event", "log")
        else:
            event, fields = "log", {"logger": rec.name, "message": rec.getMessage()}
        line = record(event, rec.levelname, **fields)
        line["ts"] = datetime.fromtimestamp(rec.created, IST).isoformat(timespec="milliseconds")
        for key, value in getattr(rec, "dss_context", {}).items():
            line.setdefault(key, value)
            if line[key] is None:
                line[key] = value
        if rec.exc_info:
            line["exception"] = self.formatException(rec.exc_info)
        return json.dumps(line, ensure_ascii=False, default=str)


class _DailyFile(logging.Handler):
    """<stem>-<IST date>.jsonl; the previous day's file is gzipped at the first line of a new day."""

    def __init__(self, directory, stem):
        super().__init__()
        self.directory, self.stem = Path(directory), stem
        self.day = None
        self.stream = None
        self.failed = False
        self._compress_old()

    def _path(self, day):
        return self.directory / f"{self.stem}-{day}.jsonl"

    def _compress_old(self):
        today = now().date().isoformat()
        for path in self.directory.glob(f"{self.stem}-????-??-??.jsonl"):
            if path.stem[len(self.stem) + 1:] != today:
                threading.Thread(target=_gzip, args=(path,), daemon=True).start()

    def emit(self, rec):
        if self.failed:
            return
        try:
            day = datetime.fromtimestamp(rec.created, IST).date().isoformat()
            if day != self.day:
                if self.stream is not None:
                    self.stream.close()
                    threading.Thread(target=_gzip, args=(self._path(self.day),), daemon=True).start()
                self.day = day
                self.stream = open(self._path(day), "a", encoding="utf-8")
            self.stream.write(self.format(rec) + "\n")
            self.stream.flush()
        except Exception as error:  # a full or read-only disk must not stop the service
            self.failed = True
            print(f"dss_logging: stopped writing {self.directory}/{self.stem}: {error}", file=sys.stdout, flush=True)


def _gzip(path):
    target = path.with_name(path.name + ".gz")
    try:
        if target.exists():  # never overwrite: append as a second gzip member
            with open(path, "rb") as src, gzip.open(target, "ab") as dst:
                shutil.copyfileobj(src, dst)
        else:
            with open(path, "rb") as src, gzip.open(str(target) + ".part", "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(str(target) + ".part", target)
        path.unlink()
    except Exception as error:
        print(f"dss_logging: could not gzip {path}: {error}", file=sys.stdout, flush=True)


class _Channel(logging.Filter):
    """main: lines marked channel=main, warnings and errors, and plain lines of loggers not in
    trace_only whose message does not start with a trace_messages prefix of that logger."""

    def __init__(self, trace_only, trace_messages=()):
        super().__init__()
        self.trace_only = tuple(trace_only)
        self.trace_messages = tuple(trace_messages)

    def filter(self, rec):
        if rec.levelno >= logging.WARNING:
            return True
        channel = getattr(rec, "channel", None)
        if channel is not None:
            return channel == "main"
        if getattr(rec, "observation", None) is not None:
            return False
        if rec.name.startswith(self.trace_only):
            return False
        return not any(rec.name == name and rec.getMessage().startswith(prefix) for name, prefix in self.trace_messages)


class _Context(logging.Filter):
    """Keep the emitting task's session fields on the record (handlers may run later)."""

    def filter(self, rec):
        if not hasattr(rec, "dss_context"):
            rec.dss_context = _context.get()
        return True


# Per-request client lines: trace only (health checks are GET and stay in the main log).
TRACE_MESSAGES = (("httpx", "HTTP Request: POST"),)


def setup(service, *, log_dir=None, trace_only=("uvicorn.error", "uvicorn.access"), trace_messages=()):
    """Console (main lines, stdout) plus the two daily files when LOG_DIR is writable."""
    global _service
    _service = service
    formatter = _Formatter()
    main = _Channel(trace_only, TRACE_MESSAGES + tuple(trace_messages))
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    console.addFilter(main)
    handlers = [console]
    directory = Path(log_dir or os.environ.get("DSS_LOG_DIR", "/app/logs"))
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".{service}.probe"
        probe.write_text("")
        probe.unlink()
        main_file = _DailyFile(directory, service)
        main_file.addFilter(main)
        trace_file = _DailyFile(directory, f"{service}-trace")
        for handler in (main_file, trace_file):
            handler.setFormatter(formatter)
        handlers += [main_file, trace_file]
    except OSError as error:
        print(f"dss_logging: no log files for {service} ({directory}: {error}); console only", flush=True)
    root = logging.getLogger()
    root.handlers[:] = handlers
    for handler in handlers:
        handler.addFilter(_Context())
    root.setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).handlers[:] = []
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").disabled = True


def log(event, *, main=False, level=logging.INFO, **fields):
    """One structured line: main=True puts it in the main log and on the console."""
    logging.getLogger("dss").log(level, event, extra={"observation": {"event": event, **fields},
                                                      "channel": "main" if main or level >= logging.WARNING else "trace"})
