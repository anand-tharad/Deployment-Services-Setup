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
| सुनापन | सुन्नपन | Numbness. The model hears हाँ सुनपन/सुनापन; the standard spelling is सुन्नपन (17 in training, सुनापन 1). Asked for on 2026-12-28. |

## Rows from the Spell-Correction module (2026-12-28)

`Spell-Correction/spell-correction.py` ranks candidate sentences with mBERT pseudo-likelihood. That is too slow for the request path, so we use only its confusion table, `confusions_updated_7k_sample.json` (2,048 entries), turned into ordinary rows. They are at the end of `word_fixes.tsv`, under a comment.

The table cannot be used as is. Many entries rewrite real words, and on the 6,374 v2 outputs those would have changed 661 places, mostly wrongly: हो रहा → होता (160), हो रही → होती (119), जकड़न → थकान (18), फूल → स्वेलिंग (17), वन → एक, पेड़ → पैर, घर में → खुजली.

A row was kept only if all of these hold:

- the heard form occurs at most 2 times in the new-2 training text (16M words; for a phrase, at least one of its words does);
- every word of the fix occurs at least 5 times;
- the edit distance is at most 0.40 of the fix's length;
- it is Devanagari only.

That kept 690 rows, for example बुकार → बुखार, दर्ध → दर्द, चककर → चक्कर, मलगम → बलगम and स्थमा → अस्थमा. Only 7 of them fire on the 6,374 v2 outputs (10 places): the table was learned from an older model's errors. The 227 rows with an edit ratio between 0.41 and 0.50 are left out until someone reviews them; they are mixed, e.g. फर्ड → दर्द and भूखता → घूमता (the speaker said चुभता).

Cost: the word-fix FST grows from 18K to 305K arcs. Applying it takes 0.08 ms per sentence, up from 0.04 ms.

To redo this with a new table:

1. Count training words on spark: `python scripts/word_fixes/train_wordfreq.py <run>/hparams.yaml wordfreq.tsv`. It reads the non-augmented shar cuts.
2. Run `python scripts/word_fixes/triage_confusions.py confusions.json wordfreq.tsv corpus.txt out.csv`. It writes the verdict for every entry, with a 6k-output hit count and an example of each.

## Requested corrections (2026-12-28)

32 rows from review of live recordings, for example उन्टी → उल्टी, इंफ्लेक्शन → इंफेक्शन, रक्त शाप → रक्तचाप, स्ट्रोल्स → स्टूल्स and यूटिया → यूटीआई. BP readings: बीपी आई / बी पी आई → बीपी हाई, and आई बीपी / हाई बीबी → हाई बीपी.

Some requested fixes were changed so they translate correctly:

- जागरूक पेशाब → **झागदार** पेशाब. With जागदार the translator gives "Waking urine"; with झागदार it gives "Foamy urine".
- जड़ कडन → जकड़न, the standard spelling.

Real words change only in the context that marks the mishearing. The contexts are defined in `word_fixes.py`:

| Word | Becomes | Only before | Left alone |
|---|---|---|---|
| चक्र | चक्कर | a form of आना | मासिक चक्र |
| लेयर | ले रहे | हैं, थे | स्किन की लेयर है |
| जारा | जाड़ा | देकर, लगकर, a form of लगना, के | the name |
| लेफ्टिनेंट | लेफ्ट एंड | राइट | लेफ्टिनेंट कर्नल |
| बीबी, बी बी | बीपी | हाई, लो, बढ़ा/बढ़ी, कम, नॉर्मल | मेरी बीबी को; बीबी आई (it can mean "wife came") |

यीशु → इशू and बीबीसी → बीपी apply everywhere, as requested, although both are common words in the training text.

Not added: पीपी and पी पी → बीपी. PP is also post-prandial sugar ("शुगर पीपी 180").

## Creatinine

Creatinine does not occur in the training text, so the model improvises its spelling. The 6,374 v2 outputs contain 18 different spellings, all in creatinine contexts (…बढ़ा हुआ है, किडनी…). The translator mistranslates 8 of them: craton, quarantine, keratin, threonine, creatine, creatrin.

Every standard spelling translates correctly, so all variants map to क्रिएटिनिन. `scripts/word_fixes/creatinine_variants.py` generates every combination of:

- onset क्र / कैर / केर / कर;
- vowel;
- ट or ट्र;
- vowel;
- ending -न / -निन / -नाइन / ….

It drops forms with two vowel signs in a row, and leaves alone any form that occurs more than twice in training (करटेन "curtain", केरेटिन "keratin"). The result is 2,318 rows, which cover all 18 spellings seen. They make `post_process.far` 5.8 MB, up from 0.3 MB.

## What it does not touch

- मोतिया on its own, which is a valid short colloquial form.
- बंद, ब्लेड and आँखें in other contexts.

## Adding a rule

A rule belongs here only if the wrong form has no other plausible meaning in this domain.

1. Add a row to `word_fixes.tsv` (spelling variants are separate rows), and test cases for what it changes and what it must leave alone.
2. Run it over the 6k evaluation outputs and read every change it makes. On 2026-12-15, these rules changed 11 outputs out of about 12k (v1 and v2), and all 11 were corrections.
3. Re-export with `export_sparrowhawk` (see [ITN.md](ITN.md)). Only `post_process.far` changes when just the rules change; it is about 30 s on spark.
