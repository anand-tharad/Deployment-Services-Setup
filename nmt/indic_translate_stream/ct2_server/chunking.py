# SPDX-License-Identifier: Apache-2.0
"""Split a Hindi final into sentence chunks, translated as one batch and rejoined.

The model drops trailing sentences of long multi-sentence inputs and cannot read past
256 source tokens, so finals go in sentence by sentence. Splits happen on the Hindi
side, after । ॥ (with or without a following space) or ? ! . followed by a space.
"""
from __future__ import annotations

import re

_SENTENCE_END = re.compile(r"(?<=[।॥])\s*|(?<=[?!.])\s+")


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(text) if s and s.strip()]


def chunk(text: str, *, max_words: int = 100, min_words: int = 4) -> list[str]:
    """Sentences, with runs over ``max_words`` cut at word boundaries and pieces under
    ``min_words`` merged into the chunk before them (or after, for a leading one)."""
    pieces: list[str] = []
    for sentence in split_sentences(text):
        words = sentence.split()
        for start in range(0, len(words), max_words):
            pieces.append(" ".join(words[start:start + max_words]))
    merged: list[str] = []
    for piece in pieces:
        if merged and (len(piece.split()) < min_words or len(merged[-1].split()) < min_words):
            merged[-1] = f"{merged[-1]} {piece}"
        else:
            merged.append(piece)
    return merged or [text.strip()]


def join(translations: list[str]) -> str:
    return " ".join(t.strip() for t in translations if t.strip())
