# Hindi inverse text normalization

Native NeMo-Speech.cpp runs the exported Hindi Sparrowhawk grammar on final
ASR hypotheses. It converts spoken numbers such as `सेवेंटी एट` to `78`.
The source grammar lives in the NeMo-text-processing fork. The ONNX Hindi-Punk
model is a separate stage.

| Setting | Default |
| --- | --- |
| `asr.itn.enabled` | `false` |
| `asr.itn.grammar_dir` | `asr/docker/itn-grammars`, relative to the master YAML |
| Language directory | `hi/` under the grammar root; a `hi-IN` request can select it |
| `asr.itn.source_dir` | Empty. Point it at the fork to export missing files during deployment. |
| `asr.itn.python` | `python3`; use the Pynini-enabled interpreter when exporting |
| Runtime paths | Host grammar directory mounts read-only at `/itn-grammars` |
| Native timing and transcript-pair logging | Off unless enabled in `observability` |

## Export and test

In the fork checkout, using the Pynini Conda environment:

```bash
conda activate hi-itn-dgx
python -m nemo_text_processing.inverse_text_normalization.hi.export_sparrowhawk \
  --output-dir /absolute/path/to/itn-grammars/hi
```

The bundle contains `tokenize_and_classify.far`, `verbalize.far`, and
`post_process.far`. From the deployment checkout root:

```bash
python3 tests/test_itn.py --source /path/to/NeMo-text-processing-fork \
  --full --far-dir /absolute/path/to/itn-grammars/hi
python3 tests/test_asr.py --config config.yaml --wav sample.wav --expect-itn 78
```

The first command runs Python ITN and checks archive keys. The second
verifies the native runtime using a recording whose expected ITN output
contains `78`.

## When settings change

- Set `grammar_dir` to the parent of `hi/`. In manual Compose, set
  `ITN_GRAMMARS_DIR` to that host directory and `NEMOTRON_ITN_MODEL_DIR=/itn-grammars`.
- When updating the grammar or spelling vocabulary, re-export all three
  FARs from the same fork revision. The master launcher exports **missing**
  files only. Replacing an existing bundle requires an explicit export and
  an ASR restart so both recognizers reload it.
- If the native build lacks Sparrowhawk support, rebuild from the
  NeMo-Speech.cpp ref configured under `asr.nemo_speech_ref`.
- Enable `observability.time_itn` for native rewrite timings.
  `observability.log_itn_text` includes transcript text in the native logs.
  Neither flag changes the WebSocket output.
