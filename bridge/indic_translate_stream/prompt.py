# SPDX-License-Identifier: Apache-2.0
"""The bodhan-ai/indic-translate prompt contract.

Vendored verbatim in substance from the model repository's
``scripts/indic_translate_prompt.py`` (identical to its ``prompt_contract.py``).
It is copied rather than imported because the model repo is a checkout of
weights, not an installable package, and its path differs between this laptop
and the Spark box. If that file ever changes upstream, this one must be
re-synced -- ``tests/test_prompt.py`` pins the rendered output so a silent
drift fails a test rather than quietly degrading translation quality.

Two rules matter, and both break silently -- a wrong prompt still yields fluent
output, just measurably worse output:

1.  The prompt names only the TARGET language. The source language is never
    stated; the model infers it. Do not write "from Hindi to English".
2.  Exactly one ``user`` turn, and no ``system`` turn. An empty or extra system
    turn changes the rendered prefix.

The same contract is used for partial and final inference. Partial translation
is not a different task with looser requirements -- it is the same task on a
shorter source, which is exactly why a final can be trusted to supersede it.
"""

from __future__ import annotations

#: ``{tgt}`` is the target-language prompt name, ``{text}`` the source text.
#: Rendered by plain string replacement, never ``str.format``, so braces inside
#: the source text are left untouched.
TEMPLATE = "Translate the following text into {tgt}:\n\n{text}"

#: The turn terminator. Passed as a stop string so a served model cannot run on
#: past the end of the translation.
STOP_STRINGS = ["<turn|>"]

#: Language code -> the exact string to substitute for ``{tgt}``. Keys are
#: FLORES-200 style ``<iso639-3>_<script>`` codes. Where a language is carried
#: in more than one script the script is spelled out in the name, and that
#: qualification is what selects the output script -- a functional part of the
#: prompt, not decoration.
LANGUAGE_NAMES: dict[str, str] = {
    "eng_Latn": "English",
    "asm_Beng": "Assamese",
    "ben_Beng": "Bengali",
    "brx_Deva": "Bodo",
    "doi_Deva": "Dogri",
    "gom_Deva": "Konkani",
    "guj_Gujr": "Gujarati",
    "hin_Deva": "Hindi",
    "kan_Knda": "Kannada",
    "kas_Arab": "Kashmiri (Perso-Arabic script)",
    "mai_Deva": "Maithili",
    "mal_Mlym": "Malayalam",
    "mar_Deva": "Marathi",
    "mni_Beng": "Manipuri (Bengali script)",
    "mni_Mtei": "Manipuri (Meitei script)",
    "npi_Deva": "Nepali",
    "ory_Orya": "Odia",
    "pan_Guru": "Punjabi",
    "san_Deva": "Sanskrit",
    "sat_Olck": "Santali",
    "snd_Arab": "Sindhi (Perso-Arabic script)",
    "snd_Deva": "Sindhi (Devanagari script)",
    "tam_Taml": "Tamil",
    "tel_Telu": "Telugu",
    "urd_Arab": "Urdu",
}

#: For the languages carried in more than one script, the script a bare name
#: resolves to. Pass the explicit code to pick the other script.
DEFAULT_SCRIPT: dict[str, str] = {
    "kashmiri": "kas_Arab",
    "manipuri": "mni_Mtei",
    "sindhi": "snd_Deva",
}

_BY_NAME = {name.casefold(): name for name in LANGUAGE_NAMES.values()}


def resolve_language(value: str) -> str:
    """Resolve a code, a bare name, or a qualified name to its prompt name.

    >>> resolve_language("eng_Latn")
    'English'
    >>> resolve_language("english")
    'English'
    """
    key = value.strip()
    if key in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[key]
    folded = key.casefold()
    if folded in _BY_NAME:
        return _BY_NAME[folded]
    if folded in DEFAULT_SCRIPT:
        return LANGUAGE_NAMES[DEFAULT_SCRIPT[folded]]
    raise ValueError(
        f"unsupported language {value!r}. Supported codes: {', '.join(sorted(LANGUAGE_NAMES))}"
    )


def build_instruction(text: str, tgt_lang: str) -> str:
    """Render the user-turn instruction for one translation request."""
    return TEMPLATE.replace("{tgt}", resolve_language(tgt_lang)).replace("{text}", text)


def build_messages(text: str, tgt_lang: str) -> list[dict[str, str]]:
    """The single-turn conversation to send as the OpenAI ``messages`` field.

    One ``user`` turn, no ``system`` turn. Do not add conversation history:
    successive partials of the same utterance are independent requests, and
    feeding the previous hypothesis back in would make the model continue a
    translation instead of producing one.
    """
    return [{"role": "user", "content": build_instruction(text, tgt_lang)}]
