# Hindi ITN grammars (deployed copy)

The FAR files that spark-d341 serves from `/srv/nemotron/itn-grammars`,
committed so a deploy can be reproduced without re-exporting. `config.yaml`
points `asr.itn.grammar_dir` here, and so does `setup_server.py`.

## `hi/` (default)

| File | Built from | md5 |
|---|---|---|
| `tokenize_and_classify.far` | NeMo-text-processing fork, working tree of 2026-12-11 15:56 (before c56c5116 / 6b28277b) | 1108143d… |
| `verbalize.far` | fork, 2026-12-08 | 0a5faae9… |
| `post_process.far` | fork `itn-number-context-fixes` + word fixes (hiatus, hernia; 2026-12-16) | 3a9dcc95… |

## `keep_decimal_words/hi/` (`asr.itn.keep_decimal_words: true`)

Spoken decimals stay words ("टू पॉइंट वन", not 2.1), so the translator reads
them and the English ITN on final translations writes the digits. Exported with
`HI_ITN_KEEP_DECIMAL_WORDS=1` (asr/ITN.md).

| File | Built from | md5 |
|---|---|---|
| `tokenize_and_classify.far` | fork `itn-number-context-fixes` + keep_decimal_words, clean export 2026-12-16 | c3d94cc4… |
| `verbalize.far` | same as `hi/` | 0a5faae9… |
| `post_process.far` | same as `hi/` | 3a9dcc95… |

Against `hi/`, this classifier differs only on spoken decimals (6 of 5548
regression phrases).

Source of truth is the fork (`anand-tharad/NeMo-text-processing`, branch
`itn-number-context-fixes`). Export with
`python -m nemo_text_processing.inverse_text_normalization.hi.export_sparrowhawk --output-dir <dir>`
from a checkout with LF line endings (`git -c core.autocrlf=false`); CRLF data
files give broken month, currency and unit tables. After the next export,
replace all files here so they match one commit.
