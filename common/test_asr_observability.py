"""Test correlation and payload opt-in without starting a service.

    python3 -m unittest discover -s common -p test_asr_observability.py
"""

import json
import unittest
from unittest.mock import patch

import asr_observability
from asr_observability import TransportObservability, current_request_id, trace_headers


class TransportTracingTest(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_generates_id_and_downstream_adopts_it(self):
        sent = []
        seen = {}

        async def send(message):
            sent.append(message)

        async def downstream(scope, receive, send):
            seen["downstream_id"] = current_request_id()
            await send({"type": "websocket.accept"})

        async def gateway(scope, receive, send):
            seen["gateway_id"] = current_request_id()
            headers = [(key.lower().encode(), value.encode()) for key, value in trace_headers().items()]
            await TransportObservability(downstream, service="translation")(
                {**scope, "headers": headers}, receive, send
            )

        with self.assertLogs("service.observability"):
            await TransportObservability(gateway, service="gateway", perimeter=True)(
                {"type": "websocket", "path": "/v1/asr", "headers": [(b"x-request-id", b"client-choice")]},
                None, send
            )
        self.assertNotEqual(seen["gateway_id"], "client-choice")
        self.assertEqual(seen["gateway_id"], seen["downstream_id"])
        self.assertEqual(dict(sent[0]["headers"])[b"x-request-id"].decode(), seen["gateway_id"])
        self.assertEqual(current_request_id(), "")

    async def test_full_payload_logging_is_opt_in(self):
        # Without dss_logging (the bridge image); with it, payloads always go to the trace file.
        await self._payloads(None, {"0": False, "1": True})

    async def test_payloads_always_with_dss_logging(self):
        await self._payloads(asr_observability.dss_logging, {"0": True, "1": True})

    async def _payloads(self, dss_logging, expected):
        event = {"type": "partial_transcript", "text": "नमस्ते", "sequence": 2}

        async def app(scope, receive, send):
            await send({"type": "websocket.send", "text": json.dumps(event)})

        async def discard(message):
            pass

        middleware = TransportObservability(app, service="bridge")
        for setting in ("0", "1"):
            with patch.dict("os.environ", {"TRACE_LOG_PAYLOADS": setting}), patch.object(
                asr_observability, "dss_logging", dss_logging
            ), self.assertLogs(
                "service.observability"
            ) as logs:
                await middleware({"type": "websocket", "path": "/v1/realtime"}, None, discard)
            sent = next(
                record.observation for record in logs.records if record.observation["event"] == "websocket.send"
            )
            self.assertEqual(sent.get("payload"), event if expected[setting] else None)
            self.assertEqual(sent["sequence"], 2)
