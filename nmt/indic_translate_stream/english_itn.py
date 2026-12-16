# SPDX-License-Identifier: Apache-2.0
"""English ITN for final translations, numbers only. The grammar is built at image
build time by nmt/english_itn/build_far.py; this needs only pynini.

Taggings are taken best first; one is rejected when it would mix words and digits
in one number ("one forty over ninety" -> "one 40 over 90", "eight thirty" ->
"eight 30") or reads a non-year as a year ("ten thirty" -> 1030). If no tagging
passes, the text is kept. Rationale: nmt/README.md (English ITN).
"""

from __future__ import annotations

import functools
import itertools
import re

_SPACE_BEFORE_PUNCT = re.compile(r"\s+([.,!?;:])")
_NUMBER_CLASSES = {"cardinal", "decimal", "measure", "money", "date"}
# A number word left as a word next to a converted number means a mixed reading.
_NUMBER_WORDS = {w for base in ("zero oh one two three four five six seven eight nine ten eleven twelve thirteen "
                                "fourteen fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty "
                                "sixty seventy eighty ninety hundred thousand lakh million").split()
                 for w in (base, base.capitalize())}
_JOINERS = {"over", "by", "and"}
# The grammar reads "seventy two" but not "seventy-two"; compounds like "twenty-one-year-old" are left alone.
_HYPHEN_TENS = re.compile(r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)-"
                          r"(one|two|three|four|five|six|seven|eight|nine)\b(?!-)", re.IGNORECASE)
_YEAR = re.compile(r'year: "(?:19|20)\d\d"')
_N_BEST = 24
# A value ends at the quote before a space: units: """ is the inch mark.
_VALUE = re.compile(r'"(.*?)"(?=\s|$)')


def _split_tokens(tagged: str) -> list[str]:
    """'tokens { a } tokens { b { c } }' -> ['tokens { a }', 'tokens { b { c } }']"""
    out, depth, start = [], 0, None
    i = 0
    while i < len(tagged):
        if tagged.startswith("tokens {", i) and depth == 0:
            start, depth, i = i, 1, i + len("tokens {")
            continue
        ch = tagged[i]
        if ch == '"':
            i = _VALUE.match(tagged, i).end() - 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append(tagged[start:i + 1])
        i += 1
    return out


def _kind(token: str) -> tuple[str, str]:
    """-> (class, name value or '')"""
    body = token[len("tokens {"):].strip()
    cls = re.match(r"\w+", body).group(0)
    value = re.match(r'name: "(.*)" }$', body)
    return cls, (value.group(1) if value else "")


def _acceptable(tokens: list[str]) -> bool:
    kinds = [_kind(t) for t in tokens]
    numeric = [c in _NUMBER_CLASSES for c, _ in kinds]
    word = [c == "name" and v in _NUMBER_WORDS for c, v in kinds]
    joiner = [c == "name" and v in _JOINERS for c, v in kinds]
    for i, (cls, _) in enumerate(kinds):
        if cls == "date" and "year:" in tokens[i] and "month:" not in tokens[i] and not _YEAR.search(tokens[i]):
            return False
        if not numeric[i]:
            continue
        for step in (-1, 1):
            j = i + step
            if 0 <= j < len(kinds) and joiner[j]:
                j += step  # "one forty over ninety": look past the joiner
            if 0 <= j < len(kinds) and word[j]:
                return False
    return True


def _fields(token: str) -> tuple[str, list[str]]:
    """'tokens { money { a: "1" b: "2" } }' -> ('money', ['a: "1"', 'b: "2"'])"""
    inner = token[len("tokens {"):-1].strip()
    cls, rest = inner.split(" ", 1)
    rest = rest.strip()[1:-1].strip()  # drop the class braces
    items, depth, cur = [], 0, ""
    for part in re.findall(r'"(?:.*?)"(?=\s|$)|\{|\}|[^\s{}"]+', rest):
        cur = f"{cur} {part}".strip()
        depth += part == "{"
        depth -= part == "}"
        if depth == 0 and (part.startswith('"') or part == "}"):
            items.append(cur)
            cur = ""
    return cls, items


class EnglishItn:
    def __init__(self, far_path: str) -> None:
        import pynini
        from pynini.lib import rewrite

        self._pynini, self._rewrite = pynini, rewrite
        far = pynini.Far(far_path, "r")
        self._classify = far["classify"]
        self._verbalize = far["verbalize"]

    def _verbalize_token(self, token: str) -> str:
        try:
            return self._rewrite.top_rewrite(self._pynini.escape(token), self._verbalize)
        except Exception:
            pass
        cls, items = _fields(token)  # NeMo also retries other field orders (money)
        for order in itertools.islice(itertools.permutations(items), 1, 24):
            candidate = f"tokens {{ {cls} {{ {' '.join(order)} }} }}"
            try:
                return self._rewrite.top_rewrite(self._pynini.escape(candidate), self._verbalize)
            except Exception:
                continue
        raise ValueError(token)

    def __call__(self, text: str) -> str:
        if not text.strip():
            return text
        source = _HYPHEN_TENS.sub(r"\1 \2", text)
        pynini = self._pynini
        try:
            lattice = self._rewrite.rewrite_lattice(pynini.escape(source), self._classify)
            best = pynini.shortestpath(lattice, nshortest=_N_BEST, unique=True)
            taggings = sorted((float(w), out) for _, out, w in best.paths().items())
        except Exception:
            return text
        for _, tagged in taggings:
            tokens = _split_tokens(tagged)
            if not _acceptable(tokens):
                continue
            try:
                out = " ".join(self._verbalize_token(t) for t in tokens)
            except ValueError:
                continue
            # NeMo emits "2004 ." where the input had "two thousand four."
            out = _SPACE_BEFORE_PUNCT.sub(r"\1", out)
            return text if out == source else out
        return text


@functools.lru_cache(maxsize=None)
def load(far_path: str) -> EnglishItn:
    """One grammar per process, shared by all sessions."""
    return EnglishItn(far_path)
