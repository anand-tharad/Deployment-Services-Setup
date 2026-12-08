# Independent service smoke tests

Run the scripts from the repository root. They return a nonzero exit status on
failure. Use a short, non-sensitive 16 kHz mono PCM16 WAV containing clear
Hindi speech for the audio tests. The WebSocket tests need the
`websockets` package. The HTTP tests use Python's standard library.

To install the WebSocket test dependency in your chosen test environment:

```bash
python3 -m pip install 'websockets>=13,<18'
```

| Component | Command |
| --- | --- |
| Hindi ITN | `python3 tests/test_itn.py --source /path/to/NeMo-text-processing-fork` |
| Hindi-Punk reconstruction (CPU) | `python3 tests/test_punctuation.py --unit` |
| Hindi-Punk inference (CUDA) | `python3 tests/test_punctuation.py --model /path/to/model_ort_fp16.onnx` |
| ASR upload, RC3, and RC6 | `python3 tests/test_asr.py --config config.yaml --wav sample.wav --mode all --primary both --require-primary` |
| Translation HTTP and WebSocket | `python3 tests/test_translation.py --config config.yaml` |
| ONNX cache/no-cache decoder regression (mock sessions) | `python3 tests/test_onnx_kv_cache.py` |
| Bridge relay and combined final | `python3 tests/test_bridge.py --config config.yaml --wav sample.wav` |
| Gateway streaming | `python3 tests/test_gateway.py --config config.yaml --wav sample.wav --end close` |
| Gateway batch | `python3 tests/test_gateway.py --config config.yaml --wav sample.wav --asr-type nemotron-batch` |
| Full local transport integration with model fixtures | `python3 tests/test_stack_e2e.py` |

- Run the standalone ITN test in the Pynini environment. Add `--full`
  for the fork's regression cases and `--far-dir /path/to/hi` to verify
  the exported archive keys. Native ITN and punctuation stages can be
  asserted through ASR with `--expect-no-itn`, `--expect-itn`, and
  `--expect-text` using known phrases from your recording.
- Run the Hindi-Punk CUDA smoke test in the environment with ONNX Runtime GPU
  and the matching CUDA libraries. The script loads the production adapter
  and defaults to `tokenizer.json` beside the model.
- For a direct translation backend check, run `test_translation.py --mode onnx`
  or `--mode vllm` with `--base-url` pointing to that model server.
  The backend ports normally stay internal to the NMT container.
  Use `--beam-size 1` with direct ONNX to compare greedy decoding across
  cache modes. The mock regression needs NumPy and the NMT service
  dependencies but does not load model files.
- Service tests accept `--base-url` to override the local or configured port,
  `--timeout` to allow for slow startup, and `--verbose` to print WebSocket
  events. The bridge needs both ASR and translation; enable it in the master
  config before deploying.
- Run `python3 tests/test_<component>.py --help` for the individual
  command examples and options. For service defaults and dependent
  settings, see the [module guides](../README.md#module-guides).
- The local stack test uses real HTTP and WebSocket handlers on temporary
  loopback ports, with synthetic outputs at the model boundaries. It needs
  the service Python dependencies but no Docker, GPU, or model files.
  Use the live service checks to verify deployed inference and GPU behavior.
