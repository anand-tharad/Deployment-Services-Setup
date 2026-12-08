# SPDX-License-Identifier: Apache-2.0
"""Two optional external services around the committed translation.

Both wrap one HTTP call each and degrade to their input on any failure --
a timeout, a connection error, a non-2xx response, or an unexpected body
never fails the utterance, it just means postprocessing didn't happen for
it. Disabled entirely (PostprocessConfig.enabled = False, the default) is
the same as both services being unreachable: a plain pass-through, with no
HTTP call made at all.
"""

from __future__ import annotations

import logging
from asr_observability import observe, trace_headers

from .config import PostprocessConfig

log = logging.getLogger("translate.postprocess")


async def apply_itn(text: str, config: PostprocessConfig) -> str:
    """ITN + punctuation on a final ASR transcript, before translation.

    Returns the service's ``final_text`` field, or ``text`` unchanged if
    postprocessing is disabled, the service is unreachable, times out, or
    answers with something unexpected.
    """
    if not config.enabled or not text.strip():
        return text
    try:
        import httpx

        async with httpx.AsyncClient(timeout=config.timeout_s) as client:
            response = await client.post(config.itn_url, json={"text": text})
            response.raise_for_status()
        final_text = response.json().get("final_text")
        if not isinstance(final_text, str):
            raise ValueError("response had no final_text field")
        if final_text != text:
            log.info("ITN/punctuation changed the text: %r -> %r", text, final_text)
        return final_text
    except Exception:
        log.warning("ITN/punctuation service failed, using raw text", exc_info=True)
        return text


async def apply_post_translation(english: str, hindi: str, config: PostprocessConfig) -> str:
    """Paraphrase/toxicity/overrides/normalization on a raw translation.

    Returns the service's ``output`` field, or ``english`` unchanged if
    postprocessing is disabled, the service is unreachable, times out, or
    answers with something unexpected.
    """
    if not config.enabled or not english.strip():
        return english
    try:
        import httpx

        async with httpx.AsyncClient(timeout=config.timeout_s) as client:
            response = await client.post(
                config.post_translate_url, json={"english": english, "hindi": hindi}, headers=trace_headers()
            )
            response.raise_for_status()
        output = response.json().get("output")
        if not isinstance(output, str):
            raise ValueError("response had no output field")
        if output != english:
            observe("translation.cleanup.changed", payload={"before": english, "after": output})
        return output
    except Exception:
        log.warning("post-translation service failed, using raw translation", exc_info=True)
        return english
