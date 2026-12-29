# Hindi ITN grammars (deployed copy)

The FAR files that spark-d341 serves from `/srv/nemotron/itn-grammars`,
committed so a deploy can be reproduced without re-exporting. `config.yaml`
points `asr.itn.grammar_dir` here, and so does `setup_server.py`.

## `hi/` (default)

| File | Built from | md5 |
|---|---|---|
| `tokenize_and_classify.far` | fork `itn-number-context-fixes` 75c73aeb, 2026-12-28 | 6f035440… |
| `verbalize.far` | same commit | 7615ee3e… |
| `post_process.far` | same commit (word fixes: 3,081 rows, see asr/WORD_FIXES.md) | 1baf54d8… |

## `keep_decimal_words/hi/` (`asr.itn.keep_decimal_words: true`)

Spoken decimals stay words ("टू पॉइंट वन", not 2.1), so the translator reads
them and the English ITN on final translations writes the digits. Exported with
`HI_ITN_KEEP_DECIMAL_WORDS=1` (asr/ITN.md).

| File | Built from | md5 |
|---|---|---|
| `tokenize_and_classify.far` | fork `itn-number-context-fixes` 75c73aeb, `HI_ITN_KEEP_DECIMAL_WORDS=1`, 2026-12-28 | 1c3668c2… |
| `verbalize.far` | same as `hi/` | 7615ee3e… |
| `post_process.far` | same as `hi/` | 1baf54d8… |

Against `hi/`, this classifier differs only on spoken decimals (6 of 5548
regression phrases).

## Ranges (2026-12-19)

Adjacent numbers are joined by a space, not a hyphen: दस पंद्रह साल → "10 15 साल",
not "10-15 साल". The translator misread the hyphen; with a space it writes
"10-15 years". Year ranges spoken with से (1990 से 2000) still give 1990-2000.
Deployed on edgexpert-d029 on 2026-12-19; the previous classifiers are in
`~/itn-grammars-backup-20261219/` there.

## 2026-12-28 (spark-d341)

All six files re-exported from one commit, 75c73aeb, and deployed on spark-d341
(spark runs `keep_decimal_words/hi/`). New since 2026-12-19: year before month
as one date (दो हजार पच्चीस नवंबर → "2025 नवंबर", was "2000 25 नवंबर"), X टू Y
pairs, एट्टी = 80, and word fixes: Spell-Correction rows, creatinine spellings,
context rules (asr/WORD_FIXES.md). The previous files are in
`~/services/Deployment-Services-Setup/.itn-grammar-backup-20261228/` on spark.
edgexpert-d029 has run them since 2026-12-29: its checkout mounts this directory.

Source of truth is the fork (`anand-tharad/NeMo-text-processing`, branch
`itn-number-context-fixes`). Export with
`python -m nemo_text_processing.inverse_text_normalization.hi.export_sparrowhawk --output-dir <dir>`
from a checkout with LF line endings (`git -c core.autocrlf=false`); CRLF data
files give broken month, currency and unit tables. After the next export,
replace all files here so they match one commit.
