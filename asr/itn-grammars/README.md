# Hindi ITN grammars (deployed copy)

The three FAR files that spark-d341 serves from `/srv/nemotron/itn-grammars/hi`,
committed so a deploy can be reproduced without re-exporting.

| File | Built from | md5 |
|---|---|---|
| `tokenize_and_classify.far` | NeMo-text-processing fork, working tree of 2026-12-11 15:56 (before c56c5116 / 6b28277b) | 1108143d… |
| `verbalize.far` | fork, 2026-12-08 | 0a5faae9… |
| `post_process.far` | fork `itn-number-context-fixes` + word fixes (2026-12-16) | 94ba483d… |

Source of truth is the fork (`anand-tharad/NeMo-text-processing`, branch
`itn-number-context-fixes`). After the next export, replace all three here so they
match one commit.
