# Hindi-Punk punctuation

One ONNX Runtime session runs inside the ASR orchestrator. It inserts
punctuation into the selected Hindi final after native ITN, preserving
source spelling and numeric spans such as `1.5` and `4 to 5`. Partials
bypass it. `text_itn` retains the native final and `text` contains the
Hindi-Punk result.

| Setting | Default |
| --- | --- |
| `asr.punctuation.enabled` | `false` |
| `asr.punctuation.model` | `hindi-punk/model_ort_fp16.onnx` under `asr.model_dir` |
| `asr.punctuation.tokenizer` | Empty, which selects `tokenizer.json` beside the model |
| Inference backend | ONNX Runtime GPU CUDA provider |
| Model input window | `512` tokens; source text beyond the window is preserved |
| Worker | One punctuation worker per ASR orchestrator process |

The model on [Hugging Face](https://huggingface.co/zicsx/Hindi-Punk/tree/main)
is the source model. Use the converted FP16 ONNX and matching tokenizer
from your validated Hindi_Punk_Final bundle.

## Test

From the deployment checkout root:

```bash
python3 tests/test_punctuation.py --unit
python3 tests/test_punctuation.py --config config.yaml
python3 tests/test_punctuation.py --model /path/to/model_ort_fp16.onnx \
  --tokenizer /path/to/tokenizer.json --runs 20
```

The first command runs CPU-only reconstruction checks. The inference tests
need a CUDA-enabled ONNX Runtime environment and the matching CUDA libraries.
Use `--text` and `--expected` to check a known prediction. The service log's
`punctuation_stage_ms` measures the final's actual wait plus punctuation work.

## When settings change

- Enable `asr.punctuation.enabled` and rebuild with `python3 deploy.py`.
  In manual Compose, set `ENABLE_HINDI_PUNCTUATION=1` and
  `NEMOTRON_PUNCT_MODEL_PATH=/models/hindi-punk/model_ort_fp16.onnx`.
  Set `NEMOTRON_PUNCT_TOKENIZER_PATH` only to override the sibling tokenizer.
- Update the model and tokenizer together. Keep both under the mounted
  `asr.model_dir` when using the master launcher. Recreate the ASR container
  to load a new model or tokenizer.
- If inference fails for a turn, the final falls back to `text_itn`. An
  invalid configured model or unavailable CUDA provider fails service
  initialization. Automatic punctuation starts only for Hindi sessions.
