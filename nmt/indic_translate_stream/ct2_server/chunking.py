# SPDX-License-Identifier: Apache-2.0
"""Split a Hindi final into chunks, translated as one batch and rejoined.

The model drops the tail of long inputs (several sentences, or one long run-on ASR
sentence) and reads at most 256 source tokens. So:
1. split after every । ॥ | (with or without a space) and after ? ! . followed by a space;
2. a sentence longer than ``long_chars`` is split after a clause-final auxiliary
   (है हैं था थी थे हूँ हूं) unless the next word continues it (कि, ना, जो, ...);
3. a piece still too long is split before a conjunction (और लेकिन पर मगर ...);
4. pieces under ``min_words`` join the piece before (a leading one joins the next);
5. a run over ``max_words`` is cut at word boundaries (last resort).
Rationale and examples: nmt/README.md (CTranslate2 chunking).
"""
from __future__ import annotations

import re

_SENTENCE_END = re.compile(r"(?<=[।॥|])\s*|(?<=[?!.])\s+")
_CLAUSE_END = {"है", "हैं", "था", "थी", "थे", "हूँ", "हूं"}
_NO_SPLIT_BEFORE = {"कि", "की", "ना", "न", "क्या", "जो"}  # "लगता है कि", "है ना"
_CONJUNCTIONS = {"और", "लेकिन", "पर", "मगर", "परंतु", "किंतु"}


def _bare(word: str) -> str:
    return word.strip(" ,।|॥.?!")


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(text) if s and s.strip(" |।॥")]


def _join_short(pieces: list[list[str]], min_words: int) -> list[list[str]]:
    out: list[list[str]] = []
    for piece in pieces:
        if out and len(piece) < min_words:
            out[-1] = out[-1] + piece
        else:
            out.append(piece)
    if len(out) > 1 and len(out[0]) < min_words:
        out[1] = out[0] + out[1]
        out.pop(0)
    return out


def split_long_sentence(sentence: str, *, long_chars: int = 150, min_words: int = 3) -> list[str]:
    """Clauses of one sentence with no end mark inside; short sentences come back whole."""
    if long_chars <= 0 or len(sentence) <= long_chars:
        return [sentence]
    words = sentence.split()
    pieces: list[list[str]] = []
    current: list[str] = []
    for i, word in enumerate(words):
        current.append(word)
        nxt = _bare(words[i + 1]) if i + 1 < len(words) else None
        if nxt and _bare(word) in _CLAUSE_END and nxt not in _NO_SPLIT_BEFORE:
            pieces.append(current)
            current = []
    if current:
        pieces.append(current)
    refined: list[list[str]] = []
    for piece in pieces:
        if len(" ".join(piece)) <= long_chars:
            refined.append(piece)
            continue
        part: list[str] = []
        for word in piece:
            if part and _bare(word) in _CONJUNCTIONS and len(part) >= min_words:
                refined.append(part)
                part = []
            part.append(word)
        if part:
            refined.append(part)
    return [" ".join(p) for p in _join_short(refined, min_words)]


def chunk(text: str, *, max_words: int = 100, min_words: int = 3, long_chars: int = 150) -> list[str]:
    pieces: list[list[str]] = []
    for sentence in split_sentences(text):
        for clause in split_long_sentence(sentence, long_chars=long_chars, min_words=min_words):
            words = clause.split()
            for start in range(0, len(words), max_words):
                pieces.append(words[start:start + max_words])
    return [" ".join(p) for p in _join_short(pieces, min_words)] or [text.strip()]


def _unquote(text: str) -> str:
    """The model opens a quote it never closes on short inputs (\"It stays high.)."""
    text = text.strip()
    if text.count('"') % 2 and text.startswith('"'):
        text = text[1:].lstrip()
    return text


def join(translations: list[str]) -> str:
    """Each part ends like a sentence; missing spaces after a stop are restored."""
    parts = [_unquote(t) for t in translations if _unquote(t)]
    if len(parts) == 1:
        return parts[0]
    merged = " ".join(p if p[-1] in ".!?" else p + "." for p in parts)
    merged = re.sub(r"([.!?])(?=[A-Za-z])", r"\1 ", merged)  # "stairs.The pain"
    return re.sub(r"\s{2,}", " ", merged).strip()
