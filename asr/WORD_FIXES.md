# Word fixes

Fixed text replacements for words the model reliably gets wrong in a way that only has one sensible reading. They live in the Hindi ITN grammar, not in the orchestrator:

- rules: `nemo_text_processing/inverse_text_normalization/hi/data/word_fixes/word_fixes.tsv` in the NeMo-text-processing fork, one row per rule: `heard<TAB>corrected[<TAB>context]`;
- code: `hi/verbalizers/word_fixes.py`, applied first in `output_format()`, so it ends up in `post_process.far`;
- tests: `tests/nemo_text_processing/hi/data_inverse_text_normalization/test_cases_word_fixes.txt` (Python and Sparrowhawk).

They therefore run wherever native ITN runs: finals, and partials when ITN partials are on. `text_no_itn` is left as the model wrote it. Rows apply in file order and match whole words only. The context column names a right context defined in `word_fixes.py` (`postposition`, `copula_or_end`); empty means anywhere.

Until 2026-12-16 the same rules were a regex step in `orchestrator/word_fixes.py`. On the 6,374 v2 outputs, the grammar and that regex step give identical results.

## Rules

| Model output | Becomes | Why |
|---|---|---|
| मोतिया बंद, मोतिया बिंद, मोतिया बींद, मोतियाबंद, मोतियाबिन्द | मोतियाबिंद | v2 starts a new word at ब, because ▁ब is a common word-start piece (बंद, seen 4,415 times in training), and then writes the ordinary word बंद. मोतियाबिंद appears only 27 times in training. Seen on clip 1795669117258-420810. |
| ब्लेड प्रेशर / प्रैशर | ब्लड प्रेशर | The speaker says "blade". There is no द in the audio (clip 1795839616685-511784). |
| आँखी, आंखी, आखि, अंखी, followed by में, से, पर, पे, का, की, के, को or तक | आँखों | A dialect form of आँख. The model writes what it hears. |
| आँखी, आंखी, आखि, अंखी, anywhere else | आँखें | Same as above. |
| नाई / नाईं followed by है, हैं, था, थी or थे, or at the end of the utterance | नहीं | The speaker says a dialect नाईं/नाहीं. The ready-made ▁नहीं piece scores only 0.21 (v1) / 0.28 (v2), so the model spells out ना-ई instead. In training, नाई means "barber" (378 times, nearly all "नाई की दुकान" image descriptions), which keeps the spelled-out form alive. Seen on clip 1795669098702-19411. "नाई की/ने/का…" is left alone. |

## What it does not touch

- मोतिया on its own, which is a valid short colloquial form.
- बंद, ब्लेड and आँखें in other contexts.

## Adding a rule

A rule belongs here only if the wrong form has no other plausible meaning in this domain.

1. Add a row to `word_fixes.tsv` (spelling variants are separate rows), and test cases for what it changes and what it must leave alone.
2. Run it over the 6k evaluation outputs and read every change it makes. On 2026-12-15, these rules changed 11 outputs out of about 12k (v1 and v2), and all 11 were corrections.
3. Re-export with `export_sparrowhawk` (see [ITN.md](ITN.md)). Only `post_process.far` changes when just the rules change; it is about 30 s on spark.
