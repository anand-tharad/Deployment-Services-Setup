# 2026-12-16: decimals in Hindi display and English translation (open)

Status: **open, decision pending.** Found in the 6,374-clip run of the deployed stack on
spark-d341 (2026-12-16). Not fixed in this release.

## Problem

`asr.itn.keep_decimal_words: true` (the `keep_decimal_words/hi` grammar) was meant to keep
spoken decimals as words, so the translator reads them and the English ITN writes the
digits. On real audio it converts only part of each decimal:

| Clip | Default grammar | keep_decimal_words grammar | Translation of the keep_decimal_words text |
|---|---|---|---|
| recording_49483_2026-11-19T05-56-59-010Z | इट वॉज़ 2.65 फिर 3.9 | इट वॉज़ टू पॉइंट 6 5 फिर 3 पॉइंट 9 | two point 6 5 then … 3 point 9 |
| recording_49749_2026-11-23T06-11-04-666Z | किडनी प्रॉब्लम 1.26 है | किडनी प्रॉब्लम, वन पॉइंट टू 6 है | one point to 6 |
| recording_49296_2026-11-17T06-49-59-438Z | 67.5 के आसपास | 60 सेवन पॉइंट फाइव के आसपास | 60 7.5 |
| recording_50112_2026-11-27T06-11-52-548Z | क्रिएटिन, 3.7 | क्रिएटिन, 3 पॉइंट 7 | (same pattern) |
| recording_49185_2026-11-16T10-28-06-333Z | 60.4 | 60 पॉइंट फोर | (same pattern) |

Only these 5 of 6,374 final texts changed because of the grammar. The other 6
differences against the morning run were run-to-run ASR variation.

## What each source form gives in translation (ct2, beam 5, spark)

| Source form sent to the translator | Result |
|---|---|
| Digits (default grammar): `2.65`, `3.9`, `1.26`, `67.5`, `3.7` | 2.65, 3.9, 3.7 kept; **1.26 and 67.5 dropped** from the English |
| English number words as spoken: टू पॉइंट सिक्स फाइव, वन पॉइंट टू सिक्स, थ्री पॉइंट सेवन | 2.65, 3.9, 67.5 right; **"one point to six"** (टू → to), **"three point intake"** (सेवन → intake) |
| Hindi words generated from the number: दो दशमलव छह पांच, एक दशमलव दो छह | **2.65, 1.26** (2 of 2) |
| Mixed (current keep_decimal_words output) | all wrong |

Small sample: a strong hint, not a measurement.

## Options

1. **Default grammar for display, Hindi decimal words only in the text sent to the translator**
   (generated from the number: 2.65 → दो दशमलव छह पांच). The English ITN on finals turns
   "two point six five" back into 2.65. Best result in the probe; adds a pre-translation step.
2. Fix `keep_decimal_words` so the whole decimal stays in words. Still hits the टू / सेवन
   mistranslations.
3. Default grammar, digits everywhere. Some values vanish from the translation.

## Current state

- spark-d341 runs `keep_decimal_words: true` (site-ct2.yaml), so it shows the mixed output.
- edgexpert-d029 runs the same settings as spark (`keep_decimal_words: true`), so it shows
  the same mixed output until this is decided.
- Repro: `/tmp/dec_tr.py` on spark (sends final transcripts to the translation WebSocket).
