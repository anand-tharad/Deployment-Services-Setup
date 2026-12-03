# SPDX-License-Identifier: Apache-2.0
"""Windowed live preview, for utterances that run for minutes.

A medical conversation is one utterance for as long as it takes -- five
minutes, with pauses while someone thinks and gaps when a microphone drops.
None of those are semantic boundaries, so none of them may be used to split
the *translation*: the committed text is one request over the complete
transcript, with the whole context, and that is non-negotiable for accuracy.

But the live preview cannot work that way. Re-translating the whole growing
transcript on every update is quadratic, and it collapses early -- measured on
a DGX Spark, a 1087-character source takes 25 s against a 10 s live budget, so
past about 600 characters every preview request simply times out and the
English freezes while the Hindi scrolls on.

So the preview is windowed, and the translation is not:

    transcript   [———— already settled ————][— open window —]
    preview      [—— appended window translations ——][stable|pending]
    committed     (at the end) ONE translation of the WHOLE transcript

Only the tail that has not been previewed yet is sent for translation, capped
at ``preview_window_chars``. A window that hits the cap has source waiting
behind it, so nothing more will be added to it: as soon as its translation
lands it is *sealed* -- appended to the settled preview text, the source
offset advanced, a fresh window opened. The window at the live edge is not
capped away; it stays open so agreement can stabilise it.

The cap is applied when the window is formed, not by trimming after an answer
comes back. That distinction is the whole thing: the transcript keeps growing
while a request is in flight, so a reactive cap lets the next request run far
past it -- measured, a 60-character setting still produced 475-character
requests. Capping at formation is what makes preview latency flat.

**This is not endpointing.** No commit is sent, the audio stream is never cut,
the ASR keeps one continuous utterance, and the final translation still sees
every word in one request. The only thing being chunked is what is on screen,
which was already declared disposable.

Three properties are what make this safe to put behind the existing protocol.

*Sealing is never a rewrite.* A seal appends the window's own translation to
the settled text, so ``stable_text`` grows and its existing bytes do not
change. What was ``pending`` is promoted to ``stable``. A client appending to
the line sees nothing unusual.

*Sealing uses the source that was actually translated.* A window is sealed
with the result of translating exactly that window, never a result for some
other span.

*Offsets are exact.* The window is carried as an absolute start offset plus
its text, so advancing past it is ``start + len(text)``. Advancing by a
stripped length instead would walk the offset backwards into real text
whenever the slice began with whitespace, and silently re-translate it.

The cost, stated plainly: windows are translated independently, so the preview
has no cross-window context and reads less well than the committed text --
pronouns and clause order at a join can be wrong. That is the price of a
preview that keeps up, and it is why the committed translation exists.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .la2 import LocalAgreement2


@dataclass(frozen=True)
class Window:
    """The span of transcript currently being previewed."""

    #: Absolute offset into the transcript where ``text`` begins.
    start: int
    text: str
    #: True when there is more un-previewed source after this window, because
    #: the window hit its size cap. Such a window is complete -- nothing more
    #: will be added to it -- so it is sealed as soon as its translation
    #: lands. A window that is *not* truncated is the live edge and stays
    #: open, accumulating agreement, until more source pushes past the cap.
    truncated: bool = False

    @property
    def end(self) -> int:
        return self.start + len(self.text)

    def __len__(self) -> int:
        return len(self.text)


@dataclass
class PreviewState:
    """Display-only segmentation of one utterance's live preview."""

    #: Translations of sealed windows, concatenated. Append-only.
    settled_text: str = ""
    #: How much of the source transcript the settled text covers.
    settled_chars: int = 0
    #: Sealed window count, for metrics.
    windows_sealed: int = 0
    #: Agreement over the open window only. Reset at every seal: a new
    #: window's translations have nothing to agree with in the old one's.
    agreement: LocalAgreement2 = field(default_factory=LocalAgreement2)

    def window(self, transcript: str, limit: int = 0) -> Window:
        """The part of the transcript not yet covered by settled text, capped.

        The cap is applied *here*, when the window is formed, rather than by
        trimming after a translation comes back. Sealing reactively is not
        enough: the transcript keeps growing while a request is in flight, so
        by the time an answer lands the tail can be far past the cap and the
        next request is huge. Measured with a 60-character cap, requests still
        reached 475 characters. Capping at formation is what makes preview
        latency flat instead of merely bounded on average.

        The cut lands on a word boundary at or before the cap, so a window
        never ends mid-word -- translating half a word produces nonsense that
        then gets sealed into the settled text.
        """
        raw = transcript[self.settled_chars :]
        leading = len(raw) - len(raw.lstrip())
        text = raw.strip()
        truncated = False
        if limit and len(text) > limit:
            cut = text.rfind(" ", 0, limit + 1)
            if cut <= 0:
                # One word longer than the whole cap. Cut it anyway; the
                # alternative is a window that can never be sealed.
                cut = limit
            text = text[:cut].rstrip()
            truncated = bool(text)
        return Window(self.settled_chars + leading, text, truncated)

    def stable_text(self, window_stable: str) -> str:
        """What a client renders as settled: everything sealed, plus whatever
        the open window has stabilised."""
        return join(self.settled_text, window_stable)

    def should_seal(self, window: Window) -> bool:
        """Seal exactly the windows that are complete.

        A truncated window has source waiting behind it, so nothing more will
        ever be added to it and its translation is as good as it will get. An
        untruncated window is the live edge: keep it open so agreement can
        stabilise it, however long the speaker pauses.
        """
        return window.truncated

    def seal(self, window: Window, translation: str) -> None:
        """Close the open window, appending its own translation."""
        if not window.text:
            return
        self.settled_text = join(self.settled_text, translation.strip())
        self.settled_chars = window.end
        self.windows_sealed += 1
        self.agreement = LocalAgreement2()


def join(left: str, right: str) -> str:
    if not left:
        return right
    if not right:
        return left
    return f"{left} {right}"
