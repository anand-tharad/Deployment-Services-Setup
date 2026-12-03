# SPDX-License-Identifier: Apache-2.0
"""Whitespace tokens that remember where they came from.

LA-2 compares token sequences but must emit *text*. Keeping each token's span
means the committed prefix is returned as a literal slice of the hypothesis
that produced it -- original spacing, original punctuation, original casing --
rather than something reassembled by ``" ".join``, which would quietly rewrite
output the client has already displayed.

Comparison is done on a normalised form (casefolded, surrounding punctuation
stripped) while the emitted text stays original. Greedy decoding usually
produces the same casing for the same prefix, but a longer source can shift a
sentence-initial capital or attach a comma, and treating those as disagreement
would stall the committed prefix for no linguistic reason.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_TOKEN = re.compile(r"\S+")

#: Stripped from a token's edges before comparison. Deliberately not the full
#: Unicode punctuation class: an internal apostrophe or hyphen is part of the
#: word, and only the edges are at issue.
_EDGE_PUNCT = ".,!?;:\"'()[]{}<>‘’“”«»।॥-—–"


@dataclass(frozen=True)
class Token:
    text: str
    start: int
    end: int


def tokenize(text: str) -> list[Token]:
    return [Token(m.group(0), m.start(), m.end()) for m in _TOKEN.finditer(text)]


def count(text: str) -> int:
    """Token count. Used for the partial-translation eligibility threshold."""
    return len(_TOKEN.findall(text))


def normalize(token: str) -> str:
    """The form two tokens are compared in. Never emitted."""
    folded = unicodedata.normalize("NFC", token).casefold()
    return folded.strip(_EDGE_PUNCT)


def normalized(tokens: list[Token]) -> list[str]:
    return [normalize(token.text) for token in tokens]


def common_prefix_len(left: list[str], right: list[str]) -> int:
    """Longest common prefix of two normalised token sequences."""
    limit = min(len(left), len(right))
    index = 0
    while index < limit and left[index] == right[index]:
        index += 1
    return index


def prefix_text(text: str, tokens: list[Token], n: int) -> str:
    """The first ``n`` tokens of ``text``, as a literal slice of it."""
    if n <= 0:
        return ""
    return text[: tokens[min(n, len(tokens)) - 1].end]


def suffix_text(text: str, tokens: list[Token], n: int) -> str:
    """Everything after the first ``n`` tokens, leading space removed."""
    if n >= len(tokens):
        return ""
    return text[tokens[n].start :]
