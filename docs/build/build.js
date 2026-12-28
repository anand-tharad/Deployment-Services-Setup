// Builds the internal engineering reference: docs/deployment-services-setup-internal-reference.docx
// (server names, git refs, captured transcripts, open issues). Stakeholder edition: build_stakeholder.js.
//   cd docs/build && npm install docx && node build.js
// Diagrams: python docs/diagrams/make_diagrams.py, then render_png.ps1. Examples: docs/examples/README.md.
const fs = require("fs");
const path = require("path");
const { d, W, BODY, ROOT, runs, H1, H1np, H2, H3, P, bullets, steps, table, code, example, exampleJson, note, figure } = require("./lib");

const DOC_DATE = "24 December 2026";
// DOC_UPTO=2 builds the release v2 document (without section 14 and the v3 notes).
const UPTO = Number(process.env.DOC_UPTO || 3);
const V3 = UPTO >= 3;
// Release history on the cover. Fill in the production date when a release goes live.
const RELEASES = [
  // [release, created, status, in production since]
  ["v1", "8 Dec 2026", "Superseded; ran on spark only", "–"],
  ["v2", "16 Dec 2026", "In production (edgexpert-d029, gateway :5020)", "16 Dec 2026"],
  ["v3 (planned)", "Not created: the changes of 17–19 Dec are uncommitted", "In experimentation (spark)", "–"],
];
const C = [];
const add = (...xs) => xs.flat().forEach((x) => C.push(x));

// ------------------------------------------------------------------ title
add(
  new d.Paragraph({ spacing: { before: 400, after: 200 }, children: [new d.TextRun({ text: "Deployment-Services-Setup", font: BODY, size: 64, bold: true, color: "1F3864" })] }),
  new d.Paragraph({ spacing: { after: 120 }, children: [new d.TextRun({ text: "Internal engineering reference: streaming Hindi speech recognition and English translation", font: BODY, size: 32, color: "3D6FA8" })] }),
  new d.Paragraph({ spacing: { after: 360 }, children: [new d.TextRun({ text: V3 ? "Release v2 as it runs in production, the release v1 it replaced, and the work toward release v3 (MPS, three RC6 processes, ITN changes)" : "Release v2 as it runs in production, and the release v1 it replaced", font: BODY, size: 26, color: "5B6573" })] }),
  table(["Item", "Value"], [
    ["Edition", "Internal: server names, git refs, captured transcripts and the open-issue list, for tracking and fixing. Not for distribution; the stakeholder edition is built from `build_stakeholder.js`."],
    ["Releases covered", V3 ? "Release v1, release v2 (in production), and the uncommitted work toward release v3" : "Release v1 and release v2 (in production)"],
    ["Author", "Anand Tharad (tharad.anand@o-health.in)"],
    ["Document date", DOC_DATE],
    ["Repository", "https://github.com/anand-tharad/Deployment-Services-Setup (private; release v1 = `main` at `07648db`, release v2 = branch `release-v2-20261216` at `64ecabe`; no tags yet)"],
    ["Built from", "`anand-tharad/NeMo-Speech.cpp` branch `feat/per-request-blank-penalty` (RC3/RC6 engine, cloned at image build); `anand-tharad/NeMo-text-processing` branch `itn-number-context-fixes` (Hindi ITN grammar, exported FARs committed here)"],
    ["Source of truth", "The code at the ref. If this document and the code disagree, the code wins."],
  ], [2600, 6400]),
  new d.Paragraph({ spacing: { before: 280, after: 120 }, children: [new d.TextRun({ text: "Release history", font: BODY, size: 26, bold: true, color: "1F3864" })] }),
  table(["Release", "Created", "Status", "In production since"], RELEASES.slice(0, UPTO), [1500, 2600, 2900, 2000]),
  new d.Paragraph({ children: [new d.PageBreak()] }),
  new d.Paragraph({ spacing: { after: 200 }, children: [new d.TextRun({ text: "Contents", font: BODY, size: 34, bold: true, color: "1F3864" })] }),
  new d.TableOfContents("Contents", { hyperlink: true, headingStyleRange: "1-2" }),
);

// ------------------------------------------------------------------ 1
add(
  H1("1. About this document"),
  P("This is the reference for how the streaming stack works, from the moment a clinician's audio reaches the gateway to the moment the Hindi transcript and its English translation leave it. Every setting is given with its reason, so you can change the code without undoing something that was done on purpose."),
  ...bullets([
    "**Sections 2–10** describe **release v2**, the release in production: architecture, the full path of one turn, the interfaces with real messages, configuration, logs, capacity, Docker deployment and tests.",
    "**Section 11** lists what is known to be wrong or unfinished in release v2.",
    "**Section 12** is the versioning and release process, including how to keep this document current.",
    "**Section 13** is **release v1** and the upgrade to **release v2**: what v1 contained, what went wrong with it, and every setting v2 changed, with the experiments behind it.",
    ...(V3 ? ["**Section 14** is the work toward **release v3** (17–19 December, not yet committed): MPS for latency and concurrency, three RC6 processes and the production sizing decided on 18 December, and the ITN changes."] : []),
  ]),
  P("Every message, response and log line in sections 4 to 7 was captured on 24 December 2026 from the release v2 stack on spark-d341 (the test server; gateway on host port 9416), using the repository's `sample.wav` (32.7 s, a staged Hindi recording with an address and symptoms) and a 6.7 s patient recording. That stack differs from production in one setting: 3 ITN normalizers per process instead of 10 (a v3 change). Long values are shortened with `...`. Measurements are from spark-d341 (NVIDIA GB10, 20 CPU cores, about 121 GB memory shared by CPU and GPU) unless stated."),
  H2("1.1 How experiments are recorded"),
  P("Between v1 and v2 many settings changed several times within a day or two while we measured them (on 10 December alone: GPU translation, translation batch size, sentence chunking, a second RC6 process, RC6 batching off and incremental ITN). Those intermediate states are **not** listed as versions. Each one appears under the setting it led to, in a **Reasoning and experiments** paragraph: what was tried, what was measured, and why the shipped value won."),
  H2("1.2 Two meanings of v1 and v2"),
  table(["Term", "Meaning"], [
    ["Release v1, v2, v3", "Releases of this repository (stack code and configuration). Always written with the word *release* when it could be confused."],
    ["Model v1, model v2", "The fine-tuned Hindi ASR checkpoints: `FastConformer-Transducer-BPE-Prompt-Streaming-new-1-averaged.gguf` (v1) and `…-new-2.gguf` (v2). Release v2 ships model v2."],
  ], [2600, 6400]),
);

// ------------------------------------------------------------------ 2
add(
  H1("2. What the stack does"),
  P("A clinician's app streams Hindi speech to the gateway. While the person speaks, the app receives partial Hindi transcripts and preview English translations; when the turn ends, it receives one final Hindi transcript (numbers written as digits, punctuated) and its final English translation. The stack is four containers: **gateway** (the public entry point), **ASR** (Nemotron streaming recognizer, RC6 and RC3), **NMT** (translation) and an optional **bridge** used for tests."),
  table(["In scope", "Out of scope (and where it lives)"], [
    ["Live streaming Hindi ASR over WebSocket, with partials and finals", "Long recorded files with chunking and stitching: bodhan-asr-service"],
    ["One-shot transcription of a short upload (`nemotron-batch` through the gateway, `POST /transcribe` on ASR)", "Model training and fine-tuning"],
    ["Hindi ITN (spoken numbers to digits) and Hindi punctuation on finals", "Hindi ITN grammar source: the NeMo-text-processing fork"],
    ["English translation: previews during speech, a final per turn, numbers as digits in the final", "Other languages: this stack is Hindi only"],
    ["One GPU host; Docker Compose; one command to set up a new server", "Multi-host scaling and load balancing across hosts"],
  ], [4500, 4500]),
  H2("2.1 Terms used in this document"),
  table(["Term", "Meaning"], [
    ["Session", "One WebSocket connection from the client to the gateway (`/v1/asr`). Carries one or more turns."],
    ["Turn (utterance)", "The audio between the start of speech and the client's `commit` (or `close`). Produces one final."],
    ["Partial / final", "A provisional transcript while audio arrives / the authoritative transcript of a turn."],
    ["Snapshot", "What the gateway sends the client: the latest Hindi text and English translation of a turn, with `is_final`."],
    ["Preview", "A provisional English translation of a partial."],
    ["RC6, RC3", "The same Nemotron FastConformer RNNT model run with right context 6 (`nemo-speech serve`, a separate native process: the primary) or right context 3 (loaded in the Python orchestrator through the C ABI: the retry)."],
    ["Blank penalty", "A value subtracted from the blank score at each RNNT step. 0 for the primary; 1.0 for the retry, which makes the decoder emit words where it would otherwise stay silent."],
    ["Retry (fallback)", "When RC6 returns an empty final, RC3 re-decodes the whole turn."],
    ["ITN", "Inverse text normalization. Hindi ITN turns spoken numbers into digits on the Hindi text (native Sparrowhawk FARs). English ITN does the same on the final English translation."],
    ["Hindi-Punk", "A Hindi punctuation model (FP16 ONNX) run on Hindi finals."],
    ["ct2", "CTranslate2: the translation runtime of release v2 (int8 weights on the GPU)."],
    ["MPS", "NVIDIA Multi-Process Service. Lets the kernels of several processes run on the GPU at the same time instead of taking turns" + (V3 ? " (14.2)." : ".")],
  ], [2200, 6800]),
);

// ------------------------------------------------------------------ 3
add(
  H1("3. Architecture"),
  ...figure("01_system_design", V3 ? "Release v2: four containers on one GPU host. Host ports are the config.yaml defaults (production uses 5020 for the gateway). Release v3 adds a third RC6 process and MPS (14)." : "Release v2: four containers on one GPU host. Host ports are the config.yaml defaults (production uses 5020 for the gateway)."),
  P("Each container is sized for what limits it:"),
  table(["Container", "What runs there", "Why there", "Ports (host → container)"], [
    ["`gateway`", "`gateway.py` (FastAPI): sessions, audio relay, joins ASR and translation results, timeouts.", "Plain Python, no GPU; the only thing clients talk to.", "9416 → 5020 (production 5020 → 5020)"],
    ["`nemotron-orchestrator`", "Orchestrator (FastAPI, RC3 in-process, Hindi-Punk) and 2 RC6 processes, supervised by `docker/entrypoint.sh`: if one exits, the container exits.", "RC6 is a native server; each process decodes its streams one after another, so streams per process set the latency (13.5).", "9413 → 8090; RC6 8082, 8083 internal"],
    ["`nmt-ct2`", "Translation service (previews, finals, English ITN) and the ct2 model server.", "One model copy batches requests from all sessions; a second copy lowered throughput (13.6).", "9414 → 8100; model 8092 internal"],
    ["`bridge` (optional)", "Standalone relay to ASR and translation for tests. The gateway does not use it.", "Test tool.", "9415 → 8200"],
  ], [1700, 3300, 2500, 1500]),
  P("ASR and NMT each bundle the model process with the light process that depends on it. Restarting either container reloads its model (seconds for RC6 and ct2). Host ports 9413–9416 were chosen because 8090, 8100, 8200 and 5020 were taken on spark by bare-metal services."),
  H2("3.1 Code map"),
  table(["Path", "Responsibility"], [
    ["`config.yaml`", "Master settings (`x-deployment`). Copied per server as `site-<host>.yaml`."],
    ["`deploy.py`", "Reads the YAML, checks model assets, detects the CUDA architecture, builds and starts ASR, NMT, bridge, gateway in order, waits for gateway `/readyz`."],
    ["`generate_env.py`", "Writes the four component `docker/.env` files from the YAML, for manual Compose."],
    ["`setup_server.py`", "New server in one command: host checks, copy models (local or `user@host:`), write the site config, run `deploy.py`."],
    ["`asr/orchestrator/app.py`", "ASR HTTP and WebSocket API (`/v1/realtime`, `/transcribe`, `/ready`). Applies Hindi-Punk to finals."],
    ["`asr/orchestrator/live_session.py`", "One streaming session: turn padding, RC6 turn, retry policy and deadline, events."],
    ["`asr/orchestrator/rc6_client.py`", "WebSocket client to RC6; least-loaded instance choice; circuit breaker; no keepalive pings."],
    ["`asr/orchestrator/pipeline.py`, `engines.py`, `nemo_sdk.py`", "RC3 through the NeMo-Speech.cpp C ABI; batch path; engine wrappers."],
    ["`asr/orchestrator/hindi_punctuation.py`", "Hindi-Punk ONNX Runtime adapter."],
    ["`asr/docker/entrypoint.sh`", "Starts N RC6 processes and the orchestrator; ITN worker pool; picks the ITN grammar variant."],
    ["`asr/docker/nemo-overlay/`", "Engine source files copied over NeMo-Speech.cpp at build time: ITN normalizer pool and incremental ITN (`nemo-overlay.md`)."],
    ["`asr/itn-grammars/`", "The deployed Hindi ITN FARs (`hi/` and `keep_decimal_words/hi/`) with their provenance."],
    ["`nmt/indic_translate_stream/core/`", "Translation engine: preview scheduling, stable-text tracking (LA-2), finals, English ITN call."],
    ["`nmt/indic_translate_stream/ct2_server/`", "ct2 model server: lanes and batching (`scheduler.py`), chunking (`chunking.py`), chunk cache (`cache.py`)."],
    ["`nmt/indic_translate_stream/english_itn.py`, `nmt/english_itn/build_far.py`", "Numbers-only English ITN and its grammar build."],
    ["`gateway/gateway.py`", "Public `/v1/asr`: session start, admission cap, streaming and batch modes, timeouts."],
    ["`common/asr_observability.py`", "Request IDs and trace logging shared by all services."],
    ["`tests/`", "Smoke tests per service and a loopback end-to-end test (Section 10)."],
    ["`asr/STREAM_PADDING.md`, `asr/TODO.md`, `asr/WORD_FIXES.md`, `issues/`", "Investigations, open items and decisions with their data."],
  ], [3300, 5700]),
  H2("3.2 Decision log"),
  P("The decisions and why they stand. Each is explained with its measurements in Section 13" + (V3 ? " or 14." : ".")),
  table(["Decision", "Reason"], [
    ["RC6 batching off", "With batching on, concurrent streams changed each other's words (\"नई बस नींद\" came back as \"नई पश्चिमी नाने\" in most of 8 concurrent copies). Off: 8 of 8 identical. History: release v1 had batching on; v2 turned it off." + (V3 ? " Re-tested for v3 on 18 December: batching reaches about 75 sessions instead of 60, but transcripts change with load (14.4), so it stays off." : "")],
    [V3 ? "Several RC6 processes: 2 in release v2, 3 planned for v3 with MPS" : "Two RC6 processes, not more threads in one", "One RC6 process decodes its streams one after another, so latency grows with streams per process long before the GPU is busy (20 streams: 1.59 s p95 on one process, 0.22 s on two)." + (V3 ? " With MPS, 3 processes gave p95 0.80 s at 60 sessions where 2 gave 1.28 s (14.4)." : "")],
    ["160 ms of zeros before and 80 ms after each turn", "−2.81 WER points with model v2 against production on 6,374 clips. The engine's end-of-stream flush decodes its own padding and invents words; real silence before the flush removes most of them."],
    ["RC3 retry at blank penalty 1.0, not 1.5", "1.5 was a mistake. 1.0 has lower WER overall and invents less text on silence. Locked by the team on 15 December."],
    ["ITN and punctuation in ASR, not in translation", "The client shows the Hindi text, so it must already be normalized; translation reads the same text. The old translation-side cleanup is off."],
    ["ct2 on the GPU, not ONNX", "The ONNX translation server stalled under previews (one final took 157 s). ct2 int8 is about 6x faster per request and has not stalled."],
    ["Long finals are split into sentences before translation", "The model drops the end of long inputs: 122 of 150 multi-sentence inputs lost a sentence, 23 after splitting."],
    ["Gateway waits at most 5 s for a final translation", "The transcript must never be held hostage by translation. Without the cap a stalled translator lost the ASR final too (13.3)."],
    ["English ITN is numbers only, finals only", "Only numbers were meant to change. Abbreviations (doctor → dr.), symbols and ordinals were left out on purpose; previews stay as the model wrote them."],
    ["Word fixes only for non-words", "Context rules on real words (आग → आँख near eye words) were rejected: they misfire. A rule is added only when the wrong form has no other plausible meaning."],
    ...(V3 ? [["MPS for all GPU processes (v3)", "Without MPS the GPU switches between the 4 GPU processes instead of running them together; at 45 sessions MPS cut p95 from 8.3 s to 0.58 s (14.3)."]] : []),
  ], [3000, 6000]),
);

// ------------------------------------------------------------------ 4
add(
  H1("4. From audio in to text out"),
  P("This section follows one streaming session through release v2. Function and file names are in `code`; read them alongside. Times are from the captured run of `sample.wav` (Section 1)."),
  H2("4.1 Session start at the gateway"),
  ...bullets([
    "The client opens `ws://<host>:<port>/v1/asr` and sends `session.start` with `assessment_id`, `lang` (`hi-IN`), `asr_type` (`nemotron-streaming`, `nemotron-batch`, `bodhan-batch`, `hi-batch`) and optionally `endpointing` (streaming only). The first message must be `session.start`; anything else is answered with an error (5.8).",
    "**Admission.** If `gateway.max_active_sessions` is above 0 and that many sessions are open, the gateway sends `{\"type\":\"error\",\"code\":\"server_busy\"}` and closes with WebSocket code 1013. The default, and the production setting, is 0 (no cap). Direct connections to the ASR or NMT ports bypass the cap.",
    "The gateway assigns a request ID before reading the first message, returns it in `session.started` and forwards it to ASR and translation (Section 7).",
    "For `nemotron-streaming` it opens one WebSocket to ASR (`/v1/realtime`, with a `session.update` carrying sample rate, language and endpointing) and one to translation (`/v1/translation`), and relays binary PCM16 frames (16 kHz mono) as they arrive.",
  ]),
  H2("4.2 ASR: turn padding and the RC6 instance"),
  ...figure("02_asr_turn", "One turn in the ASR container: padding, RC6, the retry and the stages of a final."),
  ...bullets([
    "**Start pad.** `LiveSession.push` prepends `pad_start_ms` (160) of PCM zeros to the first audio of each turn.",
    "**RC6 choice.** At the start of a turn, `Rc6Client.acquire_url()` picks the RC6 process with the fewest active streams and holds it until the turn closes.",
    "RC6 runs with right context 6, blank penalty 0, endpointing off (the client decides turn boundaries with `commit`), batching off, `--http.threads=100` (each stream holds one HTTP worker for its whole life).",
    "**No keepalive pings** on the orchestrator→RC6 socket; the orchestrator's own client socket pings every 100 s, so long silences do not drop it.",
  ]),
  H2("4.3 Partials and incremental ITN"),
  P("Each RC6 partial carries the spoken text (`text_no_itn`) and, because `NEMOTRON_ITN_PARTIALS=1`, a written form (`text`, `text_itn`) produced by **incremental ITN** (engine overlay): text is converted and frozen once it is stable (a boundary between two plain words that match the previous partial and are not among the newest 2); the final then converts only the unfrozen rest. Partials are not punctuated."),
  ...code(example("asr_stream.txt").split("\n").filter((l) => l.includes("sequence\": 17")).join("\n"), "A partial at 3.7 s (orchestrator /v1/realtime, captured)"),
  P("In the captured run 73 of the turn's words were frozen while partials arrived (47 partials converted, about 36 ms each), and the final's ITN took **18 ms** instead of a full-text pass (log line in 7.1). A partial can show a number half-converted while it is still being spoken: above, ट्वेंटी is already 20 while फाइव सेवन is still words. The final converts the whole span correctly (`25 775`)."),
  H2("4.4 Commit and the final"),
  ...steps([
    "On `commit` (or `close`), `_close_turn` pushes `pad_end_ms` (80) of zeros and calls `finish()`. A turn with no audio is not padded.",
    "If RC6's final has text, it is the final (`source: rc6_bp0`).",
    "If it is empty, RC3 re-decodes the whole turn, pads included, within `retry_deadline_s` (5 s): one encoder pass, decoded at penalty 0 and re-decoded at 1.0 for a few milliseconds more. The penalty-1.0 result wins when it has text (`policy.prefer = rc3_bp1`); otherwise whichever has text. Past the deadline the final goes out empty. In the 6,374-clip run 17.6 % of finals took this path (1,123), mostly clips of about 3 s.",
    "Native Hindi ITN converts numbers (4.5), then Hindi-Punk adds punctuation (4.6).",
    "The orchestrator sends `final_transcript` with `text_no_itn`, `text_itn`, `text`, `source`, `retried`, `retry_s` and `attempts` (5.5).",
  ]),
  P("Captured: the orchestrator's final came **0.10 s** after `commit` when called directly, and 0.37 s after `commit` in the gateway run, of which 279 ms was Hindi-Punk (the GPU was shared with bodhan-asr-service's three model processes at the time)."),
  note("The retry exists because the primary sometimes returns nothing on real speech (blank lock-in on loud or clipped speech). Penalty 1.0 recovers it but invents words on murmur and noise: see Section 11.", "info"),
  H2("4.5 Hindi ITN"),
  ...bullets([
    "Runs inside the RC6 and RC3 engines on the Sparrowhawk FARs mounted at `/itn-grammars` (`tokenize_and_classify.far`, `verbalize.far`, `post_process.far`).",
    "A pool of normalizers per process (`NEMOTRON_ITN_WORKERS`, 10 in release v2" + (V3 ? ", 3 planned for v3" : "") + ") instead of one behind a mutex; loaded at startup, not on the first final. The startup log shows `[text_normalization] N normalizer(s)` per process (6.2).",
    "Output conventions (decided 11 December): adjacent numbers are ranges, never clock times without बजे/बजकर (दो तीन दिन → 2-3 in release v2" + (V3 ? "; `2 3` with the 19 December grammar, 14.5" : "") + "); X से Y keeps से; ambiguous standalone words (एक, दो, नौ, वन, सेवन) stay words; English digits said one by one join at 3+ words (फाइव सिक्स डबल ज़ीरो वन सेवन → 560017 in the capture); units are abbreviated (kg, °F) except time units (दिनों stays दिनों).",
    "`asr.itn.keep_decimal_words: true` selects `keep_decimal_words/hi/`, a classifier that leaves spoken decimals as words so the English ITN writes the digits after translation. Production and spark run it; on real audio it converts only part of each decimal: see 11.1.",
    "**Word fixes** live in the same grammar (`post_process.far`): मोतिया बंद → मोतियाबिंद, ब्लेड प्रेशर → ब्लड प्रेशर, dialect आँखी → आँखें/आँखों, नाई before है/था or at the end → नहीं, and the non-words हाईटेस/हाइटस → हायटस, सर्निया → हर्निया. On the 6k set they changed 11 outputs, all corrections.",
  ]),
  H2("4.6 Hindi-Punk"),
  P("One ONNX Runtime CUDA session in the orchestrator punctuates the Hindi final after ITN (512-token window; text beyond it is kept). It preserves spelling and numeric spans (`1.5`, `4 to 5`). If inference fails for a turn, `text` falls back to `text_itn`. It runs only for Hindi sessions and never on partials. The service log's `punctuation_stage_ms` is its cost per final: 2–22 ms in the samples measured in December, 279 ms in the captured gateway run on a busy GPU."),
  H2("4.7 Translation previews"),
  ...bullets([
    "The gateway forwards each ASR event to the translation WebSocket. A preview is requested only when the partial has at least `min_tokens` (5) new tokens and at least `min_request_interval_ms` (300) has passed; at most one preview per utterance is in flight.",
    "Previews have a 10 s deadline and 512 output tokens. Three failed previews in a row stop previews for that utterance (`repeated_failures`). Previews go through the same chunking and cache as finals (4.8) but not through English ITN.",
    "The gateway sends a snapshot for every ASR partial, so most snapshots repeat the previous English text: in the captured 32.7 s turn the client received 337 snapshots and the English preview changed 38 times. Count fresh English updates, not messages.",
  ]),
  H2("4.8 Translation finals (ct2)"),
  ...figure("03_translation", "The translation path for a final, and the gateway's limit."),
  ...steps([
    "**Chunking** (`ct2_server/chunking.py`): split after । ॥ | and after ? ! . followed by a space (a dot inside a number does not split); a sentence over 150 characters is split after है हैं था थी थे हूँ हूं unless the next word continues the clause (कि की ना न क्या जो); a piece still over 150 characters is split before और लेकिन पर मगर परंतु किंतु; pieces under 3 words join the previous one; runs over 100 words are cut at word boundaries.",
    "**Cache** (`ct2_server/cache.py`): every translated chunk is kept in an LRU of 4,096 entries keyed by source, target, beam, token limit and text. Two requests for the same chunk at once share one decode. Previews fill the cache, so a final usually finds most of its chunks there.",
    "**ct2 scheduling** (`ct2_server/scheduler.py`): each missing chunk goes to the first lane that fits its source tokens (`short` ≤ 64, `long` ≤ 256, one worker each; an idle longer lane also takes shorter requests). Requests are batched up to 16, waiting at most 10 ms; finals are served before previews. int8_float16 on CUDA, beam 5 for previews and finals, repetition penalty 1.15, no repeated 3-grams, at most 256 source and 256 output tokens per chunk (`GET /stats`, 5.1).",
    "**Join**: each translated part ends with a full stop and parts are joined with a space; an unmatched opening quote, which the model adds to short inputs, is removed.",
    "**English ITN** (finals only, `english_itn.py`): cardinal (twenty five thousand → 25000), decimal (two point one → 2.1), money (one hundred rupees → ₹100), measure (seventy two kilograms → 72 kg; hour/minute/second left as words), years 19xx/20xx. Times, BP readings like \"one forty over ninety\", ordinals, abbreviations, emails, telephone numbers, one to twelve standing alone and fractions are left alone. If no tagging passes, the text is returned unchanged. Cost p50 0.7 ms, max 14 ms.",
  ]),
  P("Captured: the final translation of the 32.7 s turn took 502 ms in the ct2 backend (`translation.backend.response`, 7.1)."),
  H2("4.9 Back at the gateway"),
  ...bullets([
    "The gateway sends snapshots `{assessment_id, session_id, utterance_id, text, translation, is_final}`; finals also carry `raw_text` (the spoken form, before ITN and punctuation), `raw_translation` (before English ITN) and `translation_status` (5.2).",
    "**Final translation wait**: at most `GATEWAY_FINAL_TRANSLATION_TIMEOUT_S` (5 s). After it, the ASR final goes out with translation `N/A` and `translation_status: \"timeout\"` (or `error` / `unavailable`).",
    "**Close drain**: after `close`, pending translations get `GATEWAY_CLOSE_DRAIN_TIMEOUT_S` (10 s), then are flushed as timeouts.",
    "**Batch mode** (`nemotron-batch`): audio is spooled (cap 200 MiB), sent to ASR's `/transcribe`, and translated over HTTP with a 180 s limit. Batch audio is not padded (padding was measured only for streaming).",
  ]),
  P("Captured: the final with its translation reached the client **0.94 s** after `commit` (ASR 0.37 s, translation 0.50 s, the rest relay)."),
);

// ------------------------------------------------------------------ 5
add(
  H1("5. Interfaces"),
  P("Only the gateway is meant for clients. The ASR and NMT ports are published for tests and the bridge; keep them off public networks. Base URLs in these examples are spark's: gateway `127.0.0.1:9416`, ASR `127.0.0.1:9413`, NMT `127.0.0.1:9414` (in production the gateway is on `:5020`). There is no authentication on any port."),
  table(["Service and path", "Purpose", "Success"], [
    ["gateway `GET /healthz`", "Process alive.", "200"],
    ["gateway `GET /readyz`", "Probes ASR and translation; use for load balancer readiness and after deployment.", "200 ready, 503 otherwise"],
    ["gateway `WS /v1/asr`", "The client protocol (5.2–5.4).", "`session.started`"],
    ["ASR `GET /health`", "Liveness; no inference.", "200"],
    ["ASR `GET /ready`", "Readiness with `rc3`, `rc6` (URLs, circuit breaker) and `policy`.", "200, 503 while loading"],
    ["ASR `WS /v1/realtime`", "Streaming ASR used by the gateway and bridge (5.5).", "`session_started`"],
    ["ASR `POST /transcribe`", "One upload (form field `audio`), one final; `?diagnostics=1` adds the attempts (5.6).", "200"],
    ["NMT `GET /health`", "Translation service alive, with its backend.", "200"],
    ["NMT `WS /v1/translation`", "Streaming translation of ASR events (previews and finals).", ""],
    ["NMT `POST /v1/translate`", "One-shot JSON translation (5.7).", "200"],
    ["ct2 server `GET /stats` (internal, 8092)", "Settings, lane queues, cache and request counters.", "200"],
  ], [3200, 4300, 1500]),
  H2("5.1 Health and readiness"),
  ...code("curl -s http://127.0.0.1:9416/healthz", "Request"),
  ...exampleJson("gw_healthz.json", "Response"),
  ...code("curl -s http://127.0.0.1:9416/readyz", "Request"),
  ...exampleJson("gw_readyz.json", "Response"),
  ...code("curl -s http://127.0.0.1:9413/ready", "Request"),
  ...exampleJson("asr_ready.json", "Response (release v2: two RC6 URLs, retry at penalty 1.0)"),
  P("`policy.retry_bp` is the first thing to check after a deployment: images built before 15 December default to 1.5 (13.5). `rc6.breaker` opens after repeated RC6 failures; the orchestrator then sends turns straight to RC3."),
  ...code("curl -s http://127.0.0.1:9414/health", "Request"),
  ...exampleJson("nmt_health.json", "Response"),
  ...code(`docker exec nmt-ct2 python3 -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8092/stats').read().decode())"`, "ct2 server statistics (internal port; the image has no curl)"),
  ...exampleJson("ct2_stats.json", "Response (counters since the container started on 16 December)"),
  H2("5.2 Gateway: a streaming session"),
  ...code(example("gw_stream.txt"), "Captured session: sample.wav, one turn ended with commit, then close (-> client to gateway, <- gateway to client)"),
  table(["Field", "Meaning"], [
    ["`utterance_id`", "Turn number in the session, from 1."],
    ["`text`", "Hindi: written form on partials (incremental ITN), punctuated on finals."],
    ["`translation`", "English: the latest preview on partials (empty until the first preview), the final translation on finals, `N/A` when there is none."],
    ["`raw_text`, `raw_translation`", "Finals only: the spoken Hindi before ITN and punctuation; the English before English ITN."],
    ["`translation_status`", "Finals only: `ok`; `no_input` (the ASR final was empty); `empty` (the model returned nothing); `timeout` (5 s wait ran out); `error`; `unavailable` (translation service down)."],
  ], [2600, 6400]),
  note("A `close` right after a `commit` produces a second, empty final (`utterance_id` 2 above, `translation_status: \"no_input\"`). Clients must ignore finals with empty `text` (11.2).", "warn"),
  P("The English final above shows a model weakness on addresses: \"rearedKonaina agar hara560017I have\" has no spaces. This is the model's own output (`raw_translation` is the same, and the chunk join adds spaces), see 11.3."),
  H2("5.3 Ending a session with close"),
  P("Sending `close` instead of `commit` ends the last turn and the session: the final arrives, then the gateway closes the socket. Captured with the 6.7 s clip: final 0.27 s after `close`."),
  ...exampleJson("gw_close_final.json", "The final"),
  H2("5.4 Gateway: batch mode"),
  ...code(example("gw_batch.txt"), "Captured session: asr_type nemotron-batch, 6.7 s clip"),
  P("Batch sessions take one `commit`; the audio is spooled until then. `bodhan-batch` and `hi-batch` route to other services and are disabled on spark and production (`/readyz` shows `\"state\": \"disabled\"`)."),
  H2("5.5 ASR realtime protocol"),
  P("What the gateway and bridge use. A client may send `session.update` before any audio to override deployment defaults for one session (pads, endpointing, retry penalty and deadline, RC3/RC6 modes); after the first audio it is refused."),
  ...code(`-> {"type": "session.update", "session": {"pad_start_ms": 160, "pad_end_ms": 80}}
     optional, before audio; pads are clamped to 0-1000
-> binary PCM16 frames, then {"type": "commit"} per turn, {"type": "close"} at the end`, "Client messages"),
  ...code(example("asr_stream.txt"), "Captured session: sample.wav straight to the orchestrator, commit then close"),
  note("Clients must not pad audio themselves: the orchestrator already does. `{\"pad_start_ms\": 0, \"pad_end_ms\": 0}` in `session.update` turns the server pads off for one session. Word timestamps include the 160 ms start pad.", "warn"),
  H2("5.6 ASR one-shot upload"),
  ...code(`curl -s -F "audio=@recording_51323_2026-12-09T07-04-45-115Z.wav" http://127.0.0.1:9413/transcribe`, "Request"),
  ...exampleJson("asr_transcribe.json", "Response"),
  ...code(`curl -s -F "audio=@recording_51323_2026-12-09T07-04-45-115Z.wav" "http://127.0.0.1:9413/transcribe?diagnostics=1"`, "Request with diagnostics"),
  ...exampleJson("asr_transcribe_diag.json", "Response (6.7 s of audio in 0.76 s)"),
  H2("5.7 NMT one-shot translation"),
  ...code(`curl -s -H "Content-Type: application/json" -d '{"text": "<the Hindi final from 5.2>"}' http://127.0.0.1:9414/v1/translate`, "Request"),
  ...exampleJson("nmt_translate.json", "Response (6 ms: every chunk was already in the cache from the gateway run)"),
  P("Optional body fields: `target_language`, `max_new_tokens`, `timeout_s`. `truncated: true` means the output hit the token limit and is a prefix. This endpoint does not run English ITN; finals on the WebSocket path do."),
  H2("5.8 Errors"),
  table(["Where", "When", "Response"], [
    ["gateway WS", "First message is not `session.start`", example("gw_error_protocol.json").trim() + " (captured)"],
    ["gateway WS", "Session cap reached (cap above 0)", "`{\"type\": \"error\", \"code\": \"server_busy\", \"message\": \"Gateway is at session capacity\", \"request_id\": ...}` then close 1013 (from the code; the cap is off on spark and in production)"],
    ["gateway WS", "Batch session receives something other than audio, commit or close", "`{\"type\": \"error\", \"message\": \"expected binary PCM, commit, or close\"}`"],
    ["ASR HTTP", "Upload over 200 MiB / not decodable / model loading", "413 / 400 / 503 `{\"status\": \"error\", \"error\": \"...\"}`"],
    ["ASR WS", "`session.update` after audio; bad JSON; unknown event", "`{\"type\": \"error\", \"message\": \"session configuration cannot change after audio starts\"}` and similar"],
    ["NMT HTTP", "Empty text / backend failure", example("nmt_translate_400.json").trim() + " with 400 (captured) / 502"],
  ], [1500, 3200, 4300]),
);

// ------------------------------------------------------------------ 6
add(
  H1("6. Configuration"),
  P("All deployment settings are in one YAML file, `config.yaml` (`x-deployment`), read by `deploy.py`, `generate_env.py` and `setup_server.py`. Each server gets its own copy, `site-<host>.yaml` (production: `site-edgexpert-d029.yaml`, written by `setup_server.py`). Values below are those of `config.yaml` in release v2; the full file is in 9.3."),
  table(["Key", "Release v2", "Meaning"], [
    ["`cuda.version`, `cuda.arch`", "`13.0.0`, `auto`", "CUDA image tag (match the host driver); GPU architecture detected from `nvidia-smi` (121 on GB10, 90 on H200)."],
    ["`observability.log_payloads`", "`true`", "Full JSON messages (transcripts and translations) in all service logs. On in production."],
    ["`observability.time_itn`, `log_itn_text`", "`true`, `true`", "Native ITN timings; before/after ITN text in the ASR log."],
    ["`asr.port`, `asr.language`", "`9413`, `hi-IN`", ""],
    ["`asr.model_dir`, `asr.model`", "`/srv/nemotron/models`, model v2 GGUF", "Same file for RC3 and RC6."],
    ["`asr.nemo_speech_repo`, `nemo_speech_ref`", "fork, `feat/per-request-blank-penalty`", "Engine source cloned at build time; rebuild to change."],
    ["`asr.itn.enabled`, `grammar_dir`", "`true`, `asr/itn-grammars`", "Parent of `hi/`."],
    ["`asr.itn.keep_decimal_words`", "`false` (spark and production: `true`)", "Selects `keep_decimal_words/hi/` (11.1)."],
    ["`asr.itn.source_dir`, `python`", "`\"\"`, `python3`", "Optional: export missing FARs from the fork at deploy time."],
    ["`asr.punctuation.enabled`, `model`", "`true`, `hindi-punk/model_ort_fp16.onnx`", "Relative to `model_dir`; tokenizer beside it."],
    ["`translation.port`, `backend`", "`9414`, `ct2`", "`ct2`, `onnx` or `vllm`; one at a time."],
    ["`translation.ct2.model_dir`", "`/srv/translation/ct2_int8_v20`", "Carries its own `hf_tokenizer/`."],
    ["`translation.ct2.device`, `compute_type`", "`cuda`, `int8_float16`", "`cpu` uses the PyPI-wheel image and `int8_float32`."],
    ["`translation.ct2.intra_threads`", "`4`", "Threads per worker."],
    ["`translation.ct2.lanes`", "`short:64:1,long:256:1`", "name:max source tokens:workers."],
    ["`translation.ct2.max_batch_size`, `max_wait_ms`, `beam_size`", "`16`, `10`, `5`", ""],
    ["`translation.partials.enabled`, `min_tokens`, `min_request_interval_ms`", "`true`, `5`, `300`", "Preview throttle (all backends)."],
    ["`translation.onnx_*`, `vllm_*`", "", "Only for those backends. vLLM GPU share 0.22 because spark shares its GPU."],
    ["`translation.cleanup_enabled`", "`false`", "Optional external cleanup of the English output (5013)."],
    ["`bridge.enabled`, `port`", "`true`, `9415`", ""],
    ["`gateway.port`, `target_language`", "`9416`, `eng_Latn`", "Production: 5020."],
    ["`gateway.max_active_sessions`", "`0`", "Session cap; 0 = none" + (V3 ? " (60 planned for v3, 14.7)." : ".")],
  ], [3000, 2500, 3500]),
  H2("6.1 Settings outside the YAML"),
  P("Compose variables go in the component's `docker/.env` or are exported before `deploy.py`; Compose passes them to the container under the name in brackets. Image and code defaults are read inside the container but are not passed by Compose: add them to the component's `docker-compose.yml` to change them."),
  table(["Variable", "Release v2", "Where", "Meaning"], [
    ["`NEMOTRON_RC6_INSTANCES`", "`2`", "Compose", "RC6 processes on consecutive ports from 8082."],
    ["`NEMOTRON_ITN_WORKERS`", "`10`", "Compose", "ITN normalizers and postproc threads per process" + (V3 ? " (3 in v3, then the YAML key `asr.itn.workers`)." : ".")],
    ["`NEMOTRON_ITN_PARTIALS`", "`1`", "Compose", "Incremental ITN on partials; 0 = full-text ITN at the final."],
    ["`NEMOTRON_RC6_THREADS`, `NEMOTRON_RC6_BATCHING`", "`100`, `false`", "image (entrypoint)", "`--http.threads` per RC6 process; RC6 batching."],
    ["`NEMOTRON_RC3_RETRY_BLANK_PENALTY`", "`1.0`", "code", "Do not change without new evidence (13.5)."],
    ["`CT2_CHUNK_LONG_CHARS`, `CT2_CHUNK_MIN_WORDS`, `CT2_CHUNK_MAX_WORDS`, `CT2_CHUNK_PREVIEWS` (`TRANSLATE_CT2_CHUNK_*`)", "`150`, `3`, `100`, `true`", "Compose", "Chunking; `CT2_CHUNK_LONG_CHARS=0` turns off the clause split."],
    ["`CT2_CACHE_SIZE` (`TRANSLATE_CT2_CACHE_SIZE`)", "`4096`", "Compose", "0 turns the chunk cache off."],
    ["`TRANSLATE_ENGLISH_ITN` (`TRANSLATE_LANGUAGE_ENGLISH_ITN`)", "`true`", "Compose", "English ITN on final translations."],
    ["`TRANSLATE_CT2_REPETITION_PENALTY`, `TRANSLATE_CT2_NO_REPEAT_NGRAM_SIZE`, `TRANSLATE_CT2_MAX_INPUT_LENGTH`, `TRANSLATE_CT2_MAX_DECODING_LENGTH`", "`1.15`, `3`, `256`, `256`", "code", "ct2 decoding limits per chunk."],
    ["`GATEWAY_MAX_ACTIVE_SESSIONS`", "`0`", "Compose", "From `gateway.max_active_sessions`."],
    ["`GATEWAY_FINAL_TRANSLATION_TIMEOUT_S`, `GATEWAY_CLOSE_DRAIN_TIMEOUT_S`, `GATEWAY_BATCH_TRANSLATION_TIMEOUT_S`", "`5`, `10`, `180`", "code", ""],
    ["`GATEWAY_NO_TRANSLATION_TEXT`", "`N/A`", "code", "Translation text sent when none arrived."],
  ], [3300, 1500, 1300, 2900]),
  H2("6.2 Startup output"),
  P("There is no single banner; each container's entrypoint prints what it starts. Check these lines after every deployment: the ITN variant, the number of RC6 instances and normalizers, and the ct2 device."),
  ...code(example("startup_asr.txt"), "docker logs nemotron-orchestrator (spark; release v2 with 3 normalizers per process)"),
  ...code(example("startup_nmt.txt"), "docker logs nmt-ct2"),
  H2("6.3 Site files in the repository"),
  table(["File", "Server and setup"], [
    ["`config.yaml`", "Template; release v2 settings with `keep_decimal_words: false`."],
    ["`site-ct2.yaml`", "spark-d341 as deployed: model v2, ct2, `keep_decimal_words: true`, grammars from `/srv/nemotron/itn-grammars`. Production was set up from it (`--base-config site-ct2.yaml`)."],
    ["`site.yaml`", "spark-d341 before ct2: model v1, ONNX translation. Kept for reference."],
    ["`site-edgexpert-d029.yaml` (on edgexpert only, not committed)", "Production, written by `setup_server.py` on 16 December: root `/home/user1/srv`, ports 9413, 9414, 9415, 5020."],
  ], [3000, 6000]),
);

// ------------------------------------------------------------------ 7
add(
  H1("7. Logs and observability"),
  P("Every service logs to stdout (`docker logs`), one JSON object per event, plus plain-text lines from the native engine and uvicorn. The gateway creates a request ID before reading the first message and returns it in `session.started` and the `X-Request-ID` header. It forwards the ID and the arrival time (`X-Request-Received-At`) to ASR, which passes them to RC3 and RC6, and to translation, which passes them to its backend. To follow one session:"),
  ...code(`docker logs gateway 2>&1 | grep -F "$REQUEST_ID"
docker logs nemotron-orchestrator 2>&1 | grep -F "$REQUEST_ID"
docker logs nmt-ct2 2>&1 | grep -F "$REQUEST_ID"`),
  P("For the captured 32.7 s session that gave 696 gateway lines, 310 ASR lines and 584 translation lines: with `log_payloads` on, every partial is logged at each hop. Budget for that volume in production, where it is on."),
  H2("7.1 The lines that matter"),
  ...code(example("logx_gateway.txt"), "gateway: session start, finals, fallback, end (payloads omitted)"),
  P("`stream_final` gives each final's `translation_status`; `gateway.translation_fallback` is written for every final that was not `ok` (here the empty second final). `websocket.end` has the audio bytes and frames the client sent."),
  ...code(example("logx_nemotron-orchestrator.txt"), "nemotron-orchestrator: incremental ITN, finals, close"),
  P("`asr_itn_incremental` is the incremental ITN summary per turn: words frozen during partials, ITN cost at the final (`itn_ms`) and across partials (`partial_itn_ms`). On a final, `source` and `retried` say which decoder produced it and `punctuation_stage_ms` what Hindi-Punk cost."),
  ...code(example("logx_nmt-ct2.txt"), "nmt-ct2: the final's translation request"),
  H2("7.2 What is logged"),
  ...bullets([
    "Default logs: IDs, timestamps, elapsed times, event metadata, audio byte and frame counts. Never audio.",
    "`observability.log_payloads`: full JSON messages, so transcripts and translations. On in release v2 on spark and in production; turn it off where transcripts must not be stored.",
    "`time_itn` and `log_itn_text`: native ITN timings and before/after text (`asr_itn_timing`, `asr_itn`), tagged `rc6` or `rc3`.",
    "Other useful events: gateway `gateway.session_rejected` (cap), `gateway.drain_timeout`; translation `translation.backend.response` with `duration_ms` and `backend_request_id` (`<session>:<utterance>:final0` for finals).",
    "Warnings in the translation engine (for example `partial translation failed … 3 in a row`) are plain text and carry the translation session ID, not the gateway request ID.",
  ]),
  ...code(`# finals that were not translated, today
docker logs --since 24h gateway 2>&1 | grep '"stream_final"' | grep -v '"translation_status": "ok"'
# turns that needed the RC3 retry
docker logs --since 24h nemotron-orchestrator 2>&1 | grep '"type": "final_transcript"' | grep -c '"retried": true'
# slow final translations (over 2 s)
docker logs --since 24h nmt-ct2 2>&1 | grep 'final0' | python3 -c "import sys,json; [print(l[l.find('{'):].strip()) for l in sys.stdin if json.loads(l[l.find('{'):])['duration_ms']>2000]"`, "Useful queries"),
);

// ------------------------------------------------------------------ 8
add(
  H1("8. Capacity and latency"),
  P("Latency here is **from the end of the speaker's audio to the final with its translation at the client** (end to end, E2E), unless a table says ASR only. p95 is the slowest 5 %. All on spark-d341 (GB10)."),
  table(["Load", "Result", "Date"], [
    ["Realistic traffic, 6,374 recordings, 1 to 30 sessions", "0 failures. E2E p95: 1 session 0.49 s, 10 sessions 0.40 s, 20 sessions 0.79 s, 25 sessions 1.17 s, 30 sessions 3.71 s.", "10–11 Dec"],
    ["20 sessions all finishing at the same moment (worst case)", "E2E p95 2.0–2.2 s (ASR final 0.47 s, translation final about 1.7 s). 10 sessions: 1.1 s.", "10–11 Dec"],
    ["Release v2 build, 1 to 30 sessions", "No regression against 10 December; GPU memory for the whole stack 5.5–5.6 GB at every load.", "16 Dec"],
    ["Memory at 10 sessions", "About 4.5 GB RAM and 3 GB GPU for the whole stack. RC6 about 1.1–1.3 GB GPU per process; ct2 about 1.5 GB.", "11 Dec"],
    ["One session, captured (Section 5.2)", "E2E 0.94 s for a 32.7 s turn, with bodhan-asr-service's processes on the same GPU.", "24 Dec"],
  ], [3300, 4700, 1000]),
  ...bullets([
    "**Recommended limit for release v2: 20 sessions per GB10.** Above that, latency rises fast.",
    "Nothing is rejected: the gateway cap is off in production, so a 30th session is accepted and slows every other one.",
    "The limit is not the GPU being full: at 20 streams the GPU was only about 22 % busy. The GPU switches between the four GPU processes instead of running them together" + (V3 ? "; MPS removes that (14.3)." : "."),
  ]),
  note(V3 ? "With MPS and 3 RC6 processes (v3, not yet released) 60 sessions gave an ASR-final p95 of 0.80 s with all transcripts complete (14.4). The production plan decided on 18 December is 3 RC6 processes, batching off, MPS, at most 60 sessions per GPU." : "These numbers are for release v2 without MPS. Re-measure on the H200 before sizing production there.", "info"),
  P("Tools: `tests/test_gateway.py` for one session; the load harness used in December lives on spark (`/dev/shm/lt`, `stack.py`) and is not in the repository."),
);

// ------------------------------------------------------------------ 9
add(
  H1("9. Deployment with Docker"),
  ...figure("06_deployment_v2", "Release v2 as deployed in production (top) and what setup_server.py does once (bottom)."),
  H2("9.1 Prerequisites"),
  ...bullets([
    "Linux GPU host with the NVIDIA driver, Docker with Compose 2.17+ (BuildKit, `build.additional_contexts`) and the NVIDIA Container Toolkit; `docker run --rm --gpus all nvidia/cuda:13.0.0-base-ubuntu24.04 nvidia-smi` must print the GPU. Hosts that expose the GPU only through CDI are accepted. Built and tested on aarch64 GB10 (spark, edgexpert).",
    "Network at build time: GitHub (NeMo-Speech.cpp is cloned during the ASR build), PyPI, nvcr.io, openfst.org (English ITN grammar build, about 10 minutes on a cold build).",
    "Model files, never committed: the model v2 GGUF, the Hindi-Punk FP16 bundle, and the ct2 model directory (`ct2_int8_v20`, 1.0 GB).",
    "Free host ports (check `ss -ltn`).",
  ]),
  P("**RHEL hosts (e.g. the H200 server).** The same files apply, with these points:"),
  ...bullets([
    "SELinux: the mounts already carry labels (`ro,z` for models and grammars, `rw,z` for logs). Keep them when changing mounts. Log directories must be writable by UID/GID 1000:1000, the containers' user.",
    "Architecture: images are built on the host by `deploy.py`, which detects the GPU architecture (90 on H200). Do not copy the aarch64 images from spark.",
    "Driver: the CUDA 13.0.0 image needs driver 580 or newer (`nvidia-smi` shows it); on an older driver pass `--cuda-version 12.8.1` to `setup_server.py`.",
    "Docker: RHEL ships Podman by default. The scripts expect Docker CE with Compose v2 and the NVIDIA Container Toolkit.",
    "`host.docker.internal` resolves through Docker's host gateway; set `host_gateway_address` if a host needs an explicit IP.",
    "Ports: 9413–9416 were forced by bare-metal services on spark; on a new host choose with `--ports`. If the H200 is dedicated, reconsider vLLM's 0.22 GPU share.",
    "Capacity: all numbers in this document are from the GB10. Re-measure on the H200 before sizing production there.",
  ]),
  H2("9.2 A new server: setup_server.py"),
  ...code(`git clone -b release-v2-20261216 https://github.com/anand-tharad/Deployment-Services-Setup.git ~/services/Deployment-Services-Setup
cd ~/services/Deployment-Services-Setup
python3 setup_server.py --no-deploy --base-config site-ct2.yaml --root /home/user1/srv \\
    --ports 9413,9414,9415,5020 \\
    --asr-model <dir>/FastConformer-Transducer-BPE-Prompt-Streaming-new-2.gguf \\
    --punct-dir <dir>/hindi_punk_onnx --ct2-model <dir>/ct2_int8_v20
python3 deploy.py --config site-edgexpert-d029.yaml`, "How production was set up on 16 December (model paths shortened)"),
  table(["Step", "What it does", "Fails when"], [
    ["1 host checks", "Docker, Compose, NVIDIA runtime or CDI, driver CUDA version, ports, disk, write access to the root, reachability of GitHub/PyPI/nvcr.io/openfst.org, passwordless ssh to remote sources", "a tool is missing or a port is taken"],
    ["2 copy models", "to the root (`/srv` by default) in the spark layout, local or `user@host:`, rsync with resume, skipping files already there with the same size", "a source is unreachable"],
    ["3 check files", "GGUF header, tokenizer, `model.bin`, FARs", "a file is missing or truncated"],
    ["4 site YAML", "writes `site-<hostname>.yaml` from `--base-config` with the new paths and ports", ""],
    ["5 build and start", "runs `deploy.py`: builds and starts ASR, NMT, bridge, gateway in order (skipped with `--no-deploy`)", "a build step fails (network, CUDA version)"],
    ["6 wait ready", "waits for gateway `/readyz`, which probes ASR and translation", "a model does not load (`docker logs` of that container)"],
  ], [1700, 4600, 2700]),
  P("Other options: `--dry-run`, `--no-build`, `--cuda-version`, `--ct2-device cpu`. It never uses sudo; if the root is not writable it prints the command to fix it."),
  H2("9.3 The site YAML"),
  ...code(example("config_v2.yaml"), "config.yaml at release v2 (64ecabe)"),
  H2("9.4 Day-to-day operations"),
  ...bullets([
    "`python3 deploy.py --config site-<host>.yaml` builds and starts everything in order and waits for health. `--check` validates without starting. `--no-build` reuses images (runtime settings only).",
    "Rebuild (no `--no-build`) for a new engine ref, a CUDA image change, a change under `asr/docker/nemo-overlay/`, or anything in `common/`.",
    "New ITN FARs need only an ASR restart; the launcher exports **missing** FARs only, so replace a bundle explicitly and keep all three files from one fork commit.",
    "Manual Compose: `python3 generate_env.py` writes the four `docker/.env` files; start ASR and NMT before the gateway.",
  ]),
  ...code(`docker ps --filter name=gateway --filter name=nemotron --filter name=nmt --filter name=bridge
docker logs -f --since 10m nemotron-orchestrator          # startup lines, finals
docker restart nemotron-orchestrator                      # reloads RC6, RC3, ITN (seconds)
curl -s http://127.0.0.1:5020/readyz                      # production gateway
docker compose -f asr/docker/docker-compose.yml up -d     # one component, after editing its .env`),
  note("All four Compose files run under the same Compose project name, `docker` (the folder name), and so do other stacks whose compose file lives in a `docker/` folder. Never run `docker compose down` or `--remove-orphans` in one component folder: it acts on the other components too (11.4).", "warn"),
  H2("9.5 Where it runs (checked 24 December)"),
  table(["Server", "What runs"], [
    ["edgexpert-d029 (GB10), production", "Release v2 since 16 December 19:47 IST: checkout of `release-v2-20261216` at `64ecabe` in `~/services/Deployment-Services-Setup`, `site-edgexpert-d029.yaml`, gateway on `:5020`, ASR `:9413`, NMT `:9414`, bridge `:9415`. 2 RC6 processes, 10 normalizers, `keep_decimal_words`, payload logging on. The Hindi ITN FARs were replaced on 19 December with the range-with-space grammar" + (V3 ? " (a v3 change, 14.5)" : "") + "; backup in `~/itn-grammars-backup-20261219/`. bodhan-asr-service runs on the same GPU."],
    ["spark-d341 (GB10), test", "Release v2 containers from 16–17 December (gateway `:9416`) with 3 normalizers per process; the development checkout (`main` plus the uncommitted v2 and v3 changes); the load harness in `/dev/shm/lt`. bodhan-asr-service also runs here."],
  ], [2400, 6600]),
);

// ------------------------------------------------------------------ 10
add(
  H1("10. Testing"),
  P("Run from the repository root. Scripts exit non-zero on failure. Use a short, non-sensitive 16 kHz mono PCM16 WAV of clear Hindi speech (`sample.wav` in the repository root on spark)."),
  table(["Test", "Command", "Needs", "Checks"], [
    ["Hindi ITN", "`python3 tests/test_itn.py --source <fork> --full --far-dir <grammar>/hi`", "Pynini environment", "Grammar cases, including the 106 medical cases."],
    ["Hindi-Punk", "`python3 tests/test_punctuation.py --unit` / `--model <onnx>`", "CPU / CUDA", "Reconstruction of spelling and numbers / inference."],
    ["ASR", "`python3 tests/test_asr.py --config <site>.yaml --wav sample.wav --mode all --primary both --require-primary`", "running ASR", "Upload, RC3 and RC6 paths."],
    ["Translation", "`python3 tests/test_translation.py --config <site>.yaml`", "running NMT", "HTTP and WebSocket."],
    ["ct2 server and chunking", "`python3 tests/test_ct2_server.py`, `python3 nmt/tests/test_ct2_chunking.py`", "nothing / NMT", "Lanes, cache, sentence splitting."],
    ["Gateway", "`python3 tests/test_gateway.py --config <site>.yaml --wav sample.wav --end close` / `--asr-type nemotron-batch`", "whole stack", "Streaming with close draining / batch."],
    ["Whole stack, loopback", "`python3 tests/test_stack_e2e.py`", "no GPU (model fixtures)", "Message flow through all services."],
    ["Two gateways side by side", "`python gateway/scripts/compare_gateways.py <folder> --a <ws> --a-name spark --b <ws> --b-name prod`", "two stacks", "Finals for a folder, side by side."],
    ["Live listening", "`python asr/scripts/mic_compare.py --ssh`", "microphone", "Several ASR containers on the same speech."],
    ["Documentation examples", "`python3 docs/examples/capture.py ...` (12.3)", "whole stack", "Re-captures every example in this document."],
  ], [1700, 3600, 1400, 2300]),
  P("For anything that touches decoding, padding, ITN or translation, also run the 6,374-clip set (`combined_transcripts.csv`, from `nov14_30`) and the referenced clinic sets (Sept, Aug and May–July validation, 2,295 clips), and compare clip by clip with the previous release. Isolated test containers at concurrency 1 make RC6 deterministic; concurrent sessions change each other's output only when batching is on."),
);

// ------------------------------------------------------------------ 11
add(
  H1("11. Known issues and open items (release v2)"),
  H2("11.1 Decimals with keep_decimal_words"),
  P("`keep_decimal_words` converts only part of each decimal on real audio (2.65 becomes \"टू पॉइंट 6 5\", translated \"two point 6 5\"). With the default grammar, the translator drops some values (1.26, 67.5). Hindi number words generated from the digits (दो दशमलव छह पांच) translated correctly in a small probe. Options are in `issues/2026-12-16-decimals-in-translation.md`; **decision pending**. spark and production run `keep_decimal_words: true` and show the mixed output on 5 of 6,374 finals."),
  H2("11.2 An empty final after commit and close"),
  P("Found while capturing this document: a client that sends `commit` and then `close` gets a second final for a turn with no audio (`text: \"\"`, translation `N/A`, `translation_status: \"no_input\"`, 5.2). In the ASR it shows as a retry (`source: rc3_bp0`, `retried: true`, `rc3_bp1` with `\"error\": \"no captured encoding\"`). Harmless if the client ignores empty finals; a client that shows every final shows an empty one. **Suggested fix:** do not open or close a turn on `close` when no audio arrived since the last `commit`."),
  H2("11.3 Translation runs words together on names and digit strings"),
  P("In the captured final, \"हाउस नंबर 25 775 बी मुर्गे पालया कोनैना अगर हरा 560017 मुझे 4 दिन से बुखार है\" was translated \"House no.25775B Chickens rearedKonaina agar hara560017I have had a fever for 4 days.\" The same text sent alone to `/v1/translate` gives the same output, `raw_translation` equals `translation`, and the chunk join adds spaces: the model writes it. It also merges \"25 775\" into 25775. It shows on addresses and spelled-out numbers, not on clinical sentences. Needs a look at the model's detokenization and at address-like training data."),
  H2("11.4 All components share one Compose project"),
  P("The four `docker-compose.yml` files set no `name:`, so Compose names the project after the folder, `docker`. On edgexpert, `gateway`, `nmt-ct2`, `nemotron-orchestrator` and `bridge` all carry the label `com.docker.compose.project=docker`. `docker compose down` or `up --remove-orphans` in one component folder therefore treats the other three as its own orphans. bodhan-asr-service hit the same problem and now sets its own project name. **Suggested fix:** add `name: dss-asr`, `dss-nmt`, `dss-gateway`, `dss-bridge` (one per file) and recreate the containers once."),
  H2("11.5 ASR accuracy items (asr/TODO.md)"),
  ...bullets([
    "**Top priority: body part swapped and negation flipped** (आँख → हाथ, पीठ → पेट, \"है\" → \"नहीं है\"). Cause: the tokenizer gives one word of each pair a whole first piece, plus training imbalance (हाथ 7,555 vs आँख 682). Fixes need labels and training data; padding fixes only the start-of-clip share.",
    "**End of stream invents or loses words**: the engine's final flush decodes zero mel frames as audio (13.5). Masking it in the engine (as NeMo does) is the proper fix; the 80 ms end pad is a blunt one.",
    "**The retry at penalty 1.0 invents words on murmur**, including an invented negation (\"एक मिरा नहीं है\"). Proposed: accept a retry word only if its pre-penalty probability is at least about 0.3.",
    "**Word boosting** (`speech_contexts`) made WER worse (+0.18 to +1.35) because it raises the bare ▁ piece at every word start. Do not enable it until an engine change boosts only phrase continuations.",
    "Rare medical words (creatinine → क्रेडिट, सोरायसिस, myasthenia gravis, hiatus hernia) need training data; they are listed with their training counts. Translating rare terms through a substitution glossary was rejected.",
    "Standalone आधा / डेढ़ become fractions in 5 rows of the 6k set; convert only before a number or unit.",
  ]),
  H2("11.6 Other items"),
  table(["Item", "Impact", "Suggested fix"], [
    ["No session cap and no queue in production (`max_active_sessions: 0`)", "Above about 20 sessions every session slows down; nothing is refused or queued.", V3 ? "v3: cap 60 with a queue in the gateway (14.7)." : "Set a cap; add a queue in the gateway."],
    ["Engine changes live as an overlay (`asr/docker/nemo-overlay/`)", "Must be re-checked by hand when the engine ref changes.", "Move them into the NeMo-Speech.cpp fork, then delete the overlay."],
    ["Retry deadline 5 s is shared by concurrent retries", "About 330 s of audio retried at once reaches it; one long blank turn delays every short retry beside it.", V3 ? "14.9." : "Skip or shorten the retry for long turns."],
    ["`log_payloads` on in production", "Container logs hold every transcript and translation; about 1,600 lines per 30 s session across the three services.", "Decide retention, or turn it off once testing ends."],
    ["Partials can show half-converted numbers", "Display only (4.3); the final is correct.", "Hold a number span until a stable word follows it."],
    ["No version string", "A log line or response does not say which release produced it.", "Add a version to `/ready`, `/readyz` and the startup lines (12.1)."],
    ["Capacity measured on GB10 only", "H200 sizing is unknown.", "Load test on the H200."],
  ], [2900, 3300, 2800]),
);

// ------------------------------------------------------------------ 12
add(
  H1("12. Versioning and releases"),
  H2("12.1 How releases are named"),
  P("The repository has no version file and no tags yet. Releases are named by the branch or commit that was deployed:"),
  table(["Release", "Ref", "Date"], [
    ["v1", "`main` at `07648db` (\"Integrate Hindi ASR postprocessing and stack deployment\")", "8 Dec 2026"],
    ["v2", "branch `release-v2-20261216`, from `f2e550c` (\"Release v2\") to `64ecabe`", "16 Dec 2026"],
    ...(V3 ? [["v3 (planned)", "uncommitted changes in the working tree on top of `64ecabe`", "17–19 Dec 2026"]] : []),
  ], [1600, 5800, 1600]),
  P("A release groups the work toward one goal; it is not cut for every change. Recommended from now on:"),
  ...bullets([
    "Tag the releases: `git tag -a release-v1 07648db`, `git tag -a release-v2 64ecabe`, and record with each tag the engine ref and the ITN grammar commit, because the images are built from them.",
    "Keep one version string in the repository and show it in the ASR `/ready`, gateway `/readyz` and the startup lines, as bodhan-asr-service does, so a log line can always be traced to a release.",
    "A change clients must handle (a new message field, a new status) is a new release, not a patch to the current one; a change that only alters settings or internals can ride with the next release.",
  ]),
  H2("12.2 Release checklist"),
  ...steps([
    "Work on a branch in the local clone; push to spark to build and test.",
    "Run the smoke tests (Section 10), then the 6,374-clip set and the clinic sets against the previous release; report every changed clip.",
    "Run the load test at the planned session count on the target GPU, alone on the GPU.",
    "Update `config.yaml`, the site files, the module READMEs and this document: the sections the change touches, the release history on the cover, and an upgrade section like Section 13.",
    "Commit, tag, deploy with `setup_server.py` or `deploy.py`, and record the ref deployed on each server.",
  ]),
  H2("12.3 How to keep this document current"),
  ...bullets([
    "This internal reference is generated from `docs/build/build.js`, the stakeholder edition from `docs/build/build_stakeholder.js` (`cd docs/build && npm install docx && node build.js && node build_stakeholder.js`). Change both when a fact changes; the stakeholder edition leaves out server names, git refs, transcripts and the open-issue list. Edit the source, not the .docx. `DOC_UPTO=2 node build.js` builds the release v2 document without the v3 section.",
    "Diagrams: `python docs/diagrams/make_diagrams.py`, then `docs/diagrams/render_png.ps1` for the PNGs the document embeds.",
    "Examples come from `docs/examples/`, captured from a running stack: `capture.py` against the stack, the log and startup grabs listed in `docs/examples/README.md`, then `format_examples.py`. Re-capture when a message changes. Hindi audio only.",
    "Each release adds one upgrade section and moves fixed items out of Section 11. Experiments of a few days go into the reasoning of the setting they produced, not into new versions.",
    "The release history on the cover (`RELEASES` at the top of `build.js`) gets a row when a release is created, and its status and production date when it moves to production.",
  ]),
);

// ------------------------------------------------------------------ 13
add(
  H1("13. Release v1, and the upgrade to release v2"),
  ...figure("04_timeline", "Releases and the work between them."),
  H2("13.1 Release v1 (8 December 2026)"),
  P("Release v1 was the first time the whole stack was containerized and started with one command. It was built between 3 and 8 December; the intermediate commits are summarized here, not listed as versions. It ran on spark only. Production on edgexpert meanwhile ran an older checkout of this repository (`e15d465` of 5 December, with local changes, in `~/ASR/anand/exp/`) until release v2 replaced it."),
  table(["Part", "In release v1"], [
    ["ASR", "Orchestrator and **one** RC6 process in one container, supervised together; GPU architecture detected at build time. Model placeholder in the YAML; spark used model v1."],
    ["Native Hindi ITN", "Exported Sparrowhawk FARs run inside the engine on finals; one normalizer per process behind a mutex. Off by default."],
    ["Hindi-Punk", "FP16 ONNX in the orchestrator on finals; three text fields (`text_no_itn`, `text_itn`, `text`). Off by default."],
    ["Translation", "ONNX IndicTrans2 server (optional KV cache) or vLLM, as Compose profiles. Previews on (5 tokens, 300 ms)."],
    ["Bridge, gateway", "Bridge as a test relay; gateway as the public entry point, with optional Bodhan and Hindi batch backends."],
    ["Deployment", "`config.yaml` + `deploy.py` + `generate_env.py`; SELinux mount labels; module READMEs."],
    ["Observability", "Request IDs across services (`common/`), payload and ITN logging flags."],
    ["Tests", "Smoke tests per service and a loopback end-to-end test."],
  ], [2000, 7000]),
  H3("Reasoning and experiments (3–8 December)"),
  ...bullets([
    "**3 Dec:** the ASR container failed to load the NeMo-Speech library; fixed in the Dockerfile the same day. Bridge and gateway added.",
    "**5 Dec:** an optional post-translation cleanup service (`postprocess.py`, port 5013) and input/output logging of every translation request, because a clause dropped by the backend could not be seen in the logs. The cleanup is off in all later configs: source normalization belongs in ASR.",
    "**8 Dec:** a clean build on spark stopped in CMake (`normalization requires private static SentencePiece`); building SentencePiece in the ASR builder stage fixed it.",
  ]),
  H2("13.2 Release v1 settings that v2 changed"),
  table(["Setting", "Release v1", "Release v2"], [
    ["ASR model", "model v1", "model v2"],
    ["RC6", "1 process, batching on, 4 HTTP threads, keepalive pings", "2 processes, least-loaded, batching off, 100 threads, no pings to RC6"],
    ["Turn padding", "none", "160 ms before, 80 ms after"],
    ["RC3 retry blank penalty", "1.5", "1.0"],
    ["Hindi ITN", "one normalizer behind a lock, loaded on the first final, full text at the final; off by default", "pool of 10, loaded at startup, incremental on partials; on"],
    ["Hindi-Punk", "off by default", "on"],
    ["Translation", "ONNX, one decode slot, no chunking", "ct2 int8 on the GPU, batched lanes, sentence chunking, chunk cache, English ITN"],
    ["Gateway", "no limit on the final-translation wait; 180 s close drain", "5 s final wait with `translation_status`; 10 s drain; optional cap"],
    ["New server", "manual", "`setup_server.py`"],
  ], [2200, 3400, 3400]),
  ...exampleJson("config_v1.yaml", "config.yaml at release v1 (07648db), for comparison with 9.3"),
  H2("13.3 What went wrong with release v1"),
  P("On spark, a 33 s recording with previews enabled made the ONNX translation worker stall: three previews timed out at 10 s each, and the final took **157 s**, arriving after the client had left. The same final sent alone took 0.82 s; after the streaming run, the same direct request hung for 20 s with zero bytes. Disabling previews made the final arrive in 1.6 s. KV cache did not help. Short streams worked (final translation 157 ms, ITN 23–87 ms). `plan.md` records the full investigation. At 20 sessions finishing together, E2E p95 was 4.1–5.0 s, and concurrent RC6 streams changed each other's words."),
  P("The same failure reached production on 16 December: the gateway then on edgexpert (the 5 December checkout), which waits without limit, never sent `is_final` for a 54 s utterance whose ONNX previews had timed out, twice; the client saw only the socket close. Release v2 was deployed on edgexpert the same evening, and ct2 translated the same clip without stalling."),
  H2("13.4 Upgrading to release v2: what and why"),
  P("Release v2 makes the stack reliable under concurrent sessions and more accurate. Measured effect: 20 sessions finishing together went from 4.1–5.0 s to 2.0–2.2 s E2E p95; the 6,374-recording load test had 0 failures; WER against production fell from 29.63 % to 26.80 %."),
  table(["Option tried", "Result", "Decision"], [
    ["ONNX translation, with and without KV cache", "Stalled under previews (one final 157 s)", "Replaced."],
    ["ct2 on CPU", "Worked; about 11 of 20 cores at 10 sessions", "Not taken."],
    ["ct2 int8 on the GPU, one copy, batch 16", "16 req/s at 10 clients, p95 1.27 s; 7 of 7 reference sentences identical", "**Taken** (13.6)."],
    ["A second and third ct2 copy", "Throughput fell (20.7 → 14.2 req/s)", "Not taken."],
    ["RC6 batching on", "Concurrent streams changed each other's words", "Off (13.5)."],
    ["One RC6 process vs two", "20 streams: p95 1.59 s vs 0.22 s", "**Two.**"],
    ["One ITN normalizer behind a mutex", "ASR final p95 about 3.5 s at 20 sessions", "Pool, then incremental ITN (0.47 s)."],
    ["Retry penalty 1.5 vs 1.0", "1.0: lower WER, less invented text", "**1.0**, locked."],
    ["No padding vs 160 / 80 ms", "−2.81 WER points", "**160 / 80**, server side."],
  ], [3300, 3600, 2100]),
  H2("13.5 ASR changes"),
  H3("Model v2 with 160 ms / 80 ms turn padding"),
  P("**Setting:** model v2 (`…-new-2.gguf`); `pad_start_ms = 160`, `pad_end_ms = 80` in `live_session.py`, per session overridable."),
  P("**Reasoning and experiments (10–15 December).** All 6,374 clips through isolated copies of the production container, one request at a time, scored against the production non-VAD transcript (a pseudo reference) on the 5,396 clips where it is not empty:"),
  table(["Model", "Start / end pad", "WER", "Blank where production has text", "Text where production is blank"], [
    ["v1", "0 / 0 (production)", "29.63", "242", "373"],
    ["v1", "160 / 80", "27.62", "216", "354"],
    ["v2", "0 / 0", "28.70", "203", "401"],
    ["v2", "160 / 0", "27.36", "153", "442"],
    ["v2", "160 / 80", "26.82", "166", "419"],
    ["**v2, retry 1.0, server-side pads (shipped)**", "**160 / 80**", "**26.80**", "224", "376"],
  ], [2700, 1700, 1000, 1800, 1800]),
  P("Paired bootstrap: v1 0/0 → v2 160/80 is −2.81 WER points [−3.34, −2.26]; adding the 80 ms end pad alone is −0.55. The start pad's gain is real but not understood (it comes from `recording_*` files; packet size, dither and speech onset were ruled out). The end pad works because the engine's `finalize()` appends frames of mel 0.0, which is not silence (digital silence is about −16.6 per bin), and the decoder fills them with sentence-completing words (है, में, नहीं). With real silence before the flush most invented words disappear, but some real last words go too: of 30 listening clips, 11 of 12 dropped words where dropping helped were invented, while 8 of 9 where it hurt were real. The server-side implementation matched the client-padded run on 6,372 of 6,374 clips."),
  H3("RC3 retry at blank penalty 1.0"),
  P("**Setting:** `retry_blank_penalty = 1.0` (was 1.5). **Reasoning:** the 1.5 default was a mistake. Against `reference_hi_vad` on 6,374 clips (15 December): overall WER 31.80 % at 1.5, 31.58 % at 1.0; text invented on clips with an empty reference 129 vs 96. Main-ASR output is unaffected (200 of 200 control clips identical). Re-checked 16 December on model v2 with a 0.5 / 1.0 / 1.5 sweep on only the 1,123 RC6-empty clips: 0.5 loses 28 reference-confirmed negations, 1.5 invents more than it recovers. **Locked at 1.0.**"),
  H3("RC6 batching off"),
  P("**Setting:** `--asr.batching.enabled=false`. **Reasoning (10 December):** the same clip streamed 2, 4 and 8 times at once came back as \"नई पश्चिमी नाने …\" instead of \"नई बस नींद …\" in most copies with batching, and identical and correct in 8 of 8 without (25 of 25 in a later check). Unbatched, 10 concurrent 32.7 s streams still finish in real time on the GB10."),
  H3("Two RC6 processes, least-loaded"),
  P("**Setting:** `NEMOTRON_RC6_INSTANCES = 2` on ports 8082, 8083; the orchestrator sends each new turn to the process with fewest active streams. **Reasoning (10 December):** one nemo-speech process decodes its streams one after another, so streams per process set the latency, not GPU load (the GPU was only about 22 % busy at 20 streams). Final p95 after audio end: 10 streams on 1 process 0.11 s; 20 on 1 process 1.59 s; 20 over 2 processes 0.22 s; 30 over 2 processes 0.34 s (5.21 s on one)."),
  H3("RC6 HTTP threads 100"),
  P("**Setting:** `--http.threads=100`. **Reasoning:** each stream holds one HTTP worker for its whole life, and the default of 4 capped concurrent streams at 4; the next one waited in the handshake until the orchestrator gave up after 10 s. The plain `--threads` flag is silently ignored once any `--http.*` option is given (verified 10 December: `--threads=10` still capped at 4)."),
  H3("No keepalive pings to RC6; 100 s pings to clients"),
  P("**Reasoning (10 December):** the websockets library pings every 20 s and closes the connection if the pong is late; a busy RC6 answers late, so \"slow\" became \"stream dropped\": 40 concurrent streams lost 6 with pings, none without. RC6 is on localhost and every wait already has its own timeout. The orchestrator's client socket pings every 100 s so long silences do not drop it."),
  H3("Hindi ITN: normalizer pool, loaded at startup, incremental on partials"),
  P("**Setting:** engine overlay with a pool of normalizers (`NEMOTRON_ITN_WORKERS`, 10), grammar loaded at startup, `NEMOTRON_ITN_PARTIALS=1`. **Reasoning and experiments (10 December):** upstream keeps one normalizer behind a mutex, and a 30 s utterance costs 0.3–0.7 s of ITN, so when 20 sessions finished together their finals queued (ASR final p95 about 3.5 s; 3.2 s worst case on one measurement). The pool brought it to 1.0–1.7 s. Loading at startup removed a 2.9 s delay on the first finals after a restart. Then ITN was still most of the final latency (about 1.0 s of 1.16 s at 10 sessions), although most of the text had been seen unchanged in partials, so incremental ITN converts text once while partials arrive:"),
  table(["sample.wav (32.7 s)", "Full-text ITN", "Incremental"], [
    ["ITN at the final", "524 ms", "8–11 ms (74 of 76 words frozen); 18 ms in the 24 December capture"],
    ["ITN per partial", "–", "25–35 ms"],
    ["Live ASR final p95, 10 / 20 sessions", "– / 1.05–1.67 s", "0.23 / 0.47 s"],
    ["Live E2E p95, 10 / 20 sessions", "– / 2.5–2.7 s", "1.13 / 1.98–2.19 s"],
  ], [3600, 2400, 3000]),
  P("Two earlier parsers of the grammar's alignment output froze nothing, because its offsets count an ASCII character as 1 and any other code point as 2. A side effect: converting short segments avoids a long-context grammar error (full text gave `20 5 सेवन 70 5`, incremental `25 775`)."),
  H3("Hindi ITN grammar and word fixes"),
  P("**Setting:** FARs from the fork branch `itn-number-context-fixes` committed under `asr/itn-grammars` (spark's deployed copy), with the word fixes moved from an orchestrator regex step into the grammar's `post_process.far`. **Reasoning:** the rewrite for medical speech (ranges instead of clock times, English number words, ambiguous words left alone, no \"20 yr\") passed 106 of 106 test cases; on 4,383 real transcripts 66 changed, all corrections. The grammar and the old regex step gave identical results on the 6,374 model v2 outputs. Exports must come from an LF checkout: CRLF data files broke the month, currency and unit tables."),
  H3("keep_decimal_words (16 December)"),
  P("**Setting:** a second classifier exported with `HI_ITN_KEEP_DECIMAL_WORDS=1`, selected by `asr.itn.keep_decimal_words`; it differs from `hi/` on 6 of 5,548 regression phrases. RC3 uses the same variant as RC6. It shipped with the known problem of 11.1."),
  H3("Other ASR changes"),
  ...bullets([
    "`tokenizers` pinned to 0.23.3: tokenizers 1.0 removed `Tokenizer.no_padding()`, which Hindi-Punk uses.",
    "`asr/scripts/mic_compare.py` (live listening against several ASR containers) and `asr/scripts/padding_repro/` (the padding study).",
  ]),
  H2("13.6 Translation changes"),
  H3("ct2 on the GPU instead of ONNX"),
  P("**Setting:** `translation.backend: ct2`, CTranslate2 compiled with CUDA for the GB10 (`Dockerfile.ct2-gpu`), int8_float16, model `ct2_int8_v20`. **Reasoning and experiments (9–11 December):** the ONNX server stalled (13.3); ct2 on CPU worked but used about 11 of 20 cores at 10 sessions; ct2 on GPU:"),
  table(["Measure", "Before (ONNX / CPU)", "ct2 on GPU"], [
    ["One 30 s utterance", "3.9–4.1 s", "0.6 s"],
    ["1 / 5 / 10 clients, requests per second", "0.88 / 2.0 / 2.9", "5.3 / 11.3 / 16.0"],
    ["p95 at 1 / 5 / 10 clients", "2.5 / 4.9 / 6.0 s", "0.39 / 0.96 / 1.27 s"],
    ["Maximum on one GPU", "about 3 req/s", "about 74 req/s"],
    ["Model on disk / GPU memory per copy", "3.9 GB / about 5.4 GB", "1.0 GB / about 1.5 GB"],
  ], [3400, 2800, 2800]),
  P("GPU translation matched the reference model on 7 of 7 reference sentences. The GPU image is 5.1 GB (CPU image 1.3 GB). The ONNX and vLLM profiles stay available. The translation service also got request deadlines and one `IndicProcessor` per request (a shared one deadlocked)."),
  H3("Batching, lanes and one copy"),
  P("**Setting:** batch up to 16, 10 ms wait, lanes `short:64:1,long:256:1`, finals before previews, one model copy. **Experiments (10 December):** batching gave about 4x the throughput of one request at a time (5.5 → 20.7–23.5 req/s). Batch 8 → 16 cut final p95 at 10 sessions from 1.49 to 0.90 s and at 30 sessions from 3.16 to 1.99 s. A second and third model copy each lowered throughput (20.7 → 14.2 req/s at 20 concurrent requests), so one copy per GPU. Separate short and long lanes keep short finals from waiting behind long ones."),
  H3("Sentence chunking of finals and previews; chunk cache"),
  P("**Reasoning:** the model drops the end of long inputs. Spark clip `recording_51978_…05-33-01` (443 characters, commas only) lost everything after \"diabetes\", including a 2004 bypass; a 184-character final lost \"no blood in the urine\". On 150 multi-sentence inputs, outputs missing a sentence went from 122 to 23, English words per Hindi word from 0.54 to 1.03, inputs cut at the length limit from 5 to 0. Chunks are decoded together, so the wait is set by the longest chunk and latency drops (443 characters: 318 ms → 182 ms, complete). Long previews lost their end the same way and took about 1.3 s, so (16 December) previews are chunked too and every chunk is cached: long-preview p50 1,275 → 189 ms, long finals about 300 → 2 ms (all chunks cached), 3–5x fewer model requests on long utterances, 75 % hit rate in a real session."),
  H3("English ITN on final translations (16 December)"),
  P("**Reasoning:** the translator writes numbers as words (\"a fever of one hundred and two degrees\"). The grammar is NeMo's English ITN restricted to number classes; whitelist, electronic, ordinals and a separate quick decimal fix that briefly existed the same day were removed, because only numbers were meant to change. On 500 real spark translations only numbers changed. The grammar is compiled at image build (OpenFst 1.8.3 and pynini 2.1.6.post1 from source, since no aarch64 wheel exists; about 10 minutes on a cold build, cached after)."),
  H3("Preview throttle exposed"),
  P("The preview settings (5 tokens, 300 ms) were already the defaults; release v2 puts them in the YAML so a deployment can reduce model load without a rebuild."),
  H2("13.7 Gateway changes"),
  ...bullets([
    "**Final-translation cap 5 s** with `N/A` and `translation_status` on every final; **close drain 10 s** (was 180 s); batch translation 180 s. Reason: a stuck translator should cost seconds, not minutes, and never the transcript (13.3).",
    "**Session cap** (`gateway.max_active_sessions`, `server_busy`, close 1013), off by default until the stack is measured.",
    "The test client reads a 16 kHz WAV without ffmpeg; `compare_gateways.py` streams a folder to two gateways and writes the finals side by side.",
  ]),
  H2("13.8 Deployment changes"),
  ...bullets([
    "`setup_server.py` (9.2), with `--base-config` to copy another site's settings and acceptance of CDI-only GPU hosts. Production was set up with it.",
    "`config.yaml` now reflects the deployment (ITN and punctuation on, ct2, payload logging on); `site.yaml` and `site-ct2.yaml` are spark's configs; the deployed FARs are committed.",
  ]),
  H2("13.9 Tried, and what came of it"),
  table(["Tried", "Result", "Decision"], [
    ["Word boosting (`speech_contexts`) for medical words", "WER +0.18 to +1.35: it raises the bare ▁ piece at every word start", "Not enabled (11.5)."],
    ["Padding on the client side", "Same result as server-side pads on 6,372 of 6,374 clips", "Moved to the server, so clients cannot forget it or pad twice."],
    ["Post-translation cleanup service (port 5013)", "Normalization belongs before translation", "Kept, off everywhere."],
    ["Quick decimal fix in English ITN (16 December)", "Changed more than numbers", "Removed the same day."],
    ["Context rules on real Hindi words (आग → आँख near eye words)", "Misfire on real uses", "Rejected; word fixes only for non-words."],
    ["Glossary substitution of rare terms before translation", "Swaps real words", "Rejected; rare terms go to training data."],
    ["Translation KV cache on ONNX", "Did not prevent the stall", "Not needed with ct2."],
  ], [3300, 3500, 2200]),
  H2("13.10 Upgrade steps"),
  ...steps([
    "`git fetch && git checkout release-v2-20261216` (or run `setup_server.py` on a new server, 9.2).",
    "Copy the model v2 GGUF, the Hindi-Punk bundle and `ct2_int8_v20` to the server; set their paths and `translation.backend: ct2` in the site YAML; choose `keep_decimal_words` (11.1).",
    "`python3 deploy.py --config site-<host>.yaml` (a full build: new engine overlay, ct2 image with the English ITN grammar).",
    "Verify: ASR `/ready` shows `\"retry_bp\": 1.0` and two RC6 URLs (5.1); the startup lines show two RC6 instances and the normalizers (6.2); `docker logs nmt-ct2` shows `device=cuda`; gateway `/readyz` is ready; `tests/test_gateway.py` passes.",
  ]),
  P("**Rollback:** check out `07648db` and redeploy, or keep release v2 and switch `translation.backend` back to `onnx` with `--no-build` if only translation misbehaves."),
  H2("13.11 Regression results for the release"),
  table(["Check", "Result"], [
    ["6,374 clips, model v2, server pads, retry 1.0, against production non-VAD", "WER 26.80 % (production 29.63 %); 5,251 RC6 finals identical between retry 1.0 and 1.5"],
    ["Load test, 1 to 30 sessions (16 Dec)", "No regression against 10 December; GPU memory 5.5–5.6 GB"],
    ["Load test, 6,374 recordings, 1 to 30 sessions (10–11 Dec)", "0 failures; E2E p95 0.79 s at 20 sessions"],
    ["6,374-clip run of the deployed stack (16 Dec)", "5 finals changed by `keep_decimal_words` (11.1)"],
    ["Production clip that lost its final on 16 December (54 s)", "Translated by ct2 without stalling; final delivered"],
  ], [4200, 4800]),
);

// ------------------------------------------------------------------ 14
if (V3) {
add(
  H1("14. Toward release v3: MPS, three RC6 processes and ITN changes"),
  P("Work of 17–19 December. It is not committed and not released: some of it is in the working tree of the development checkout, the MPS setup exists only in the load-test harness on spark, and one grammar change already runs in production. This section collects it the way a release section would, so it can become release v3."),
  H2("14.1 What and why"),
  P("Release v2 serves about 20 sessions per GB10. Above that latency rises steeply, although the GPU is mostly idle (about 22 % busy at 20 streams). Release v2 runs four GPU processes (2 RC6, the orchestrator with RC3 and Hindi-Punk, and the ct2 server), each with its own CUDA context, and without MPS the GPU switches between contexts instead of running them together. The production target is 60 sessions per GPU."),
  table(["Option tried", "Result", "Decision"], [
    ["More RC6 processes without MPS (v2: 2 instead of 1)", "Helps per-process queueing, but the processes still take turns on the GPU", "Kept at 2 for v2."],
    ["MPS for all GPU processes", "45 sessions: p95 8.3 s → 0.58 s, no failures", "**Taken** (14.3)."],
    ["RC6 batching on, with MPS", "About 75 sessions within the latency target, but transcripts change with load (660 → 646 of 721 identical); one unexplained 12 s connection drop", "Not taken."],
    ["3 RC6 processes + MPS, batching off", "60 sessions: p95 0.80 s, 2 finals over 1 s; same transcripts as 2 processes", "**Taken** (14.4)."],
    ["Two full stacks on one MPS daemon", "p95 1.01 s at 60 sessions, twice the memory", "Not taken: one stack with 3 RC6 is better."],
    ["Rebased engine (NeMo-Speech.cpp on upstream)", "Same accuracy (clinic sets 23.28 % vs 23.29 %), same latency unbatched", "Not adopted yet."],
  ], [3300, 3800, 1900]),
  H2("14.2 How MPS is set up"),
  ...figure("05_mps", "The MPS layout used in the tests of 17–18 December."),
  P("In the load-test harness on spark (`/dev/shm/lt`) a dedicated container runs the MPS control daemon and the ASR and NMT containers join it. The daemon and the clients must run as the same user (1000:1000, the containers' user) and share the host IPC namespace:"),
  ...code(`mkdir -p /dev/shm/mps/pipe /dev/shm/mps/pipe-log
docker run -d --name mps-daemon --gpus all --ipc=host -u 1000:1000 \\
  -e CUDA_MPS_PIPE_DIRECTORY=/dev/shm/mps/pipe \\
  -e CUDA_MPS_LOG_DIRECTORY=/dev/shm/mps/pipe-log \\
  -v /dev/shm/mps:/dev/shm/mps \\
  --entrypoint nvidia-cuda-mps-control nemotron-orchestrator:latest -f`, "Start the daemon"),
  ...code(`services:
  orchestrator:            # and the same for nmt-ct2
    ipc: host
    environment:
      CUDA_MPS_PIPE_DIRECTORY: "/dev/shm/mps/pipe"
      CUDA_MPS_LOG_DIRECTORY: "/dev/shm/mps/pipe-log"`, "Compose override for the clients"),
  P("The daemon log lists one client per GPU process: 4 for one v2 stack and 8 for two stacks (5 are expected with 3 RC6 processes). The harness can also set `CUDA_MPS_ACTIVE_THREAD_PERCENTAGE` per container; no run with a limit is in the reports. Use a private pipe directory, never the system default, so other users' GPU work is not attached to this daemon. bodhan-asr-service, on the same hosts, starts a container-private daemon instead (`/tmp/nvidia-mps` inside its container); that is the simpler option for the release, because nothing outside the stack has to be started first."),
  H2("14.3 Results: MPS"),
  P("17 December, spark, one copy of release v2 (2 RC6, batching off, ITN 3 per process); nov14_30 recordings at real-time pacing; latency from audio end to the final at the client:"),
  table(["Sessions", "Without MPS (same stack, same day)", "With MPS", "With MPS and unbatched RC3 retries"], [
    ["20", "p50 0.26 s, p95 0.72 s, max 1.68 s", "0.16 / 0.47 / 0.65 s", "0.16 / 0.37 / 0.68 s"],
    ["30", "0.87 / 3.05 / 12.03 s", "0.21 / 0.46 / 1.14 s", "0.21 / 0.42 / 0.95 s"],
    ["45", "2.97 / **8.30** / 45.01 s", "0.28 / **0.58** / 1.49 s", "0.29 / 0.58 / 1.76 s"],
    ["60", "not run", "0.40 / 1.21 / 2.83 s", "0.42 / 1.24 / 3.07 s"],
    ["75", "not run", "0.19 / 2.21 / 4.64 s", "0.60 / 2.15 / 3.85 s"],
  ], [1300, 2700, 2400, 2600]),
  P("No request failed in any run. The runs were stopped when p95 passed 1.5 s. **Two full stacks on one MPS daemon** (8 clients, the gateway load split between them): p95 0.73 s at 40 sessions, 1.01 s at 60, 1.28 s at 75, 1.99 s at 90, 4.90 s at 120; CPU rose from 31 % to 57 %. A run of 2 and 3 stacks was started and interrupted (no results)."),
  H2("14.4 Results: RC6 processes and batching"),
  P("**Decision (18 December):** RC6 batching stays **off**; **3 RC6 processes**; MPS on; at most **60 concurrent sessions** per GPU, sessions beyond 60 queued. **Evidence (17–18 December, controlled harness: 721 measured clips plus background traffic per level, one stack, MPS on; ASR final latency after audio end; a different harness from 14.3, so the numbers are not directly comparable):**"),
  table(["Setup", "Sessions", "p50 s", "p95 s", "max s", "Finals over 1 s", "Identical of 721"], [
    ["current engine, batching off, 2 RC6", "40", "0.26", "0.53", "0.75", "0", "683"],
    ["", "50", "0.32", "0.72", "1.25", "9", "683"],
    ["", "60", "0.42", "1.28", "2.71", "66", "683"],
    ["**current engine, batching off, 3 RC6**", "40", "0.25", "0.52", "0.95", "0", "683"],
    ["", "50", "0.31", "0.63", "0.98", "0", "683"],
    ["", "60", "0.36", "**0.80**", "1.06", "**2**", "683"],
    ["current engine, batching on, 2 RC6", "60", "0.35", "0.70", "1.35", "2", "660"],
    ["", "75", "0.41", "0.79", "1.10", "6", "656"],
    ["", "90", "0.57", "1.10", "1.54", "65", "646"],
    ["rebased engine, batching off, 2 RC6", "40", "0.26", "0.53", "0.78", "0", "721"],
    ["", "60", "0.42", "1.31", "2.49", "56", "721"],
    ["", "75", "0.62", "2.13", "3.67", "168", "721"],
    ["rebased engine, batching on, 1 RC6", "60", "0.33", "0.62", "0.90", "0", "686"],
    ["", "75", "0.38", "0.69", "0.95", "0", "690"],
    ["", "90", "0.46", "0.92", "1.30", "19", "692"],
  ], [3000, 1000, 900, 900, 900, 1100, 1200]),
  ...bullets([
    "**Identical** means the same Hindi transcript as the rebased engine with batching off at 20 sessions; the current engine differs from it on 38 clips at any load, which is the engine difference, not load.",
    "**3 processes vs 2:** same transcripts, and at 60 sessions p95 0.80 s instead of 1.28 s with 2 instead of 66 finals over 1 s.",
    "**Batching on** reaches about 75 sessions within the same latency, but changes transcripts with load and flips near-tie words; one batching run also had an unexplained 12 s connection drop. So it stays off.",
    "**The rebased engine** (image `nemotron-orchestrator:rebase`) is as accurate as the current one (clinic sets WER 23.28 % vs 23.29 %; Common Voice 11.64 % vs 11.63 %), but it is not adopted yet; `nemo_speech_ref` is unchanged.",
  ]),
  H2("14.5 Other changes in the working tree"),
  table(["Change", "Files", "Reason"], [
    ["ITN workers 10 → 3, and configurable as `asr.itn.workers`", "`config.yaml`, `site-ct2.yaml`, `deploy.py`, `asr/docker/docker-compose.yml`, `entrypoint.sh`", "Each normalizer is about 230 MB once warm; 3 per process held latency at 15 streams. ITN time on a final stayed 32–40 ms p99 at 40–80 sessions in the 18 December runs with 3 per process. Running on spark since 17 December."],
    ["RC3 retries unbatched (`batching=False` in `pipeline.py`)", "`asr/orchestrator/pipeline.py`", "The SDK default batched concurrent retries and mixed them: 12 identical 3.4 s retries gave 3 × \"हां पुतिया बीम है।\" and 9 × \"पुतिया बीम है।\"; unbatched, 12 of 12 identical. No latency cost under MPS (14.3)."],
    ["Hindi ITN: adjacent numbers joined by a space, not a hyphen", "`asr/itn-grammars/` FARs (fork `3fc493be`), README", "दस पंद्रह साल → \"10 15 साल\". The translator misread \"10-15\"; with a space it writes \"10-15 years\". Year ranges with से (1990 से 2000) still give 1990-2000. **Already in production** on edgexpert since 19 December."],
    ["`compare_gateways.py` with one gateway", "`gateway/scripts/`", "Record one gateway's finals without a second target."],
    ["Retry deadline measurements", "`asr/TODO.md`", "14.9."],
  ], [2600, 2900, 3500]),
  H2("14.6 Resources"),
  table(["Resource", "Release v2 (10 sessions, no MPS)", "With MPS, 60–75 sessions"], [
    ["ASR container", "about 3 GB GPU for the stack, RC6 1.1–1.3 GB per process", "8–9 GB memory, 2.6–3.3 CPU cores"],
    ["ct2 container", "about 1.5 GB GPU", "about 1 GB memory, 2.3 cores"],
    ["GPU", "about 22 % busy at 20 streams", "73 % on average, 95–96 % at sampled moments"],
    ["MPS server", "–", "about 60 MB GPU"],
  ], [2200, 3400, 3400]),
  H2("14.7 Configuration for release v3"),
  table(["Setting", "Release v2", "Release v3 (planned)"], [
    ["`NEMOTRON_RC6_INSTANCES`", "`2`", "`3`"],
    ["`asr.itn.workers` (`NEMOTRON_ITN_WORKERS`)", "`10` (not in the YAML)", "`3`, in the YAML"],
    ["RC3 retry batching", "SDK default (batched)", "off"],
    ["MPS", "none", "one daemon for the stack (or container-private, 14.2); `ipc: host` and the two `CUDA_MPS_*` variables for ASR and NMT"],
    ["`gateway.max_active_sessions`", "`0`", "`60`, with a queue for sessions beyond 60 (to be written: today the gateway rejects with `server_busy`)"],
    ["Hindi ITN grammar", "ranges with a hyphen", "ranges with a space (19 December FARs)"],
  ], [3000, 2500, 3500]),
  H2("14.8 What is still missing before v3 can be released"),
  ...figure("06_deployment_v3", "The planned release v3 layout: three RC6 processes and one MPS server for all GPU processes."),
  ...steps([
    "`NEMOTRON_RC6_INSTANCES=3` as a Compose default or YAML key.",
    "MPS in Compose (or container-private in the ASR and NMT containers), and a test of what happens to every client when the MPS server faults, because they share it.",
    "`gateway.max_active_sessions: 60` and a queue in the gateway for sessions beyond 60.",
    "The two reruns in 14.9, alone on the GPU, and a re-measure on the H200.",
    "Commit, tag `release-v3`, and update this document (cover, sections 2–10, a release section).",
  ]),
  H2("14.9 Open measurements and decisions"),
  H3("Measurements that need a rerun"),
  P("Two runs on 18 December shared the GPU with another team's job (gemma4) and gave results that do not follow the load:"),
  ...bullets([
    "**Planned layout under load** (3 RC6, ITN 3 per process, translation lanes 1+1): E2E p95 2.57 s at 40 sessions, 8.08 s at 60, but 0.94 s at 70. With 2 short-lane translation workers: 1.09 s at 60; with ITN 6 per process: 0.83 s at 60. ITN time on finals was 32–40 ms p99 in all of them, so ITN was not the difference.",
    "**Long turns** (240 clips of 30–180 s, 6.9 h): at 20 sessions E2E p50 2.5 s, p95 5.1 s, with translation the larger part (p50 1.3–3.5 s depending on length). At 40 and 60 sessions most finals hit 45 s, a timeout in the test path; at 70 sessions p50 was 3.2 s. With 2 short-lane translation workers: 60 sessions p50 2.2 s, p95 4.4 s, max 45 s.",
  ]),
  P("Rerun both alone on the GPU before deciding the translation lane count, the ITN workers or the cap for long turns. gemma4 has been stopped since 22 December, but bodhan-asr-service now runs on spark's GPU with its own MPS daemon."),
  H3("Retry deadline vs turn length"),
  P("Measured 17 December with noise audio so the retry always runs (RC3 unbatched): one retry costs about 15 ms per second of audio (60 s → 0.89 s, 180 s → 2.64 s, 300 s → 4.45 s). Concurrent retries run one after another and finish together, so their cost adds: 4 × 60 s → 3.7 s, 8 × 36 s → 3.9–4.4 s. The 5 s deadline is reached at about 330 s of audio being retried at once, and one long blank turn delays every short retry beside it. Proposed: keep 5 s and skip the retry, or retry only the last 30 s, for turns over about 60 s, since long blank turns are mostly silence or noise, where penalty 1.0 invents words."),
  H3("Padding on the rebased engine"),
  P("The padding grid was re-run on the rebased engine against **real references** on the clinic sets (2,295 clips, 40 sessions). Against the shipped 160/80: 0/80 −0.51 WER points [−0.96, −0.05]; 80/80 −0.02; 240/80 −0.11; every setting without the end pad was worse (+0.37 to +0.70). The original decision used pseudo references on the 6,374-clip set with the current engine. No decision has been taken: the end pad stays, and whether to drop the start pad needs the same check on the current engine and on the body-part and negation clips."),
  H2("14.10 Upgrade steps for the changes so far"),
  ...steps([
    "Pull the working-tree changes (or the commit that will contain them) onto the server.",
    "Replace both grammar bundles with the 19 December FARs (`hi/` md5 `a2dfc259…`, `keep_decimal_words/hi/` md5 `30eb82a3…`; `verbalize.far` and `post_process.far` unchanged). Keep the previous ones as a backup. Production already has them.",
    "Set `asr.itn.workers: 3` in the site YAML and run `python3 deploy.py --config site-<host>.yaml` (rebuild: `pipeline.py` changed).",
    "Verify: the ASR startup lines show `[text_normalization] 3 normalizer(s)` (6.2); a clip with दस पंद्रह साल gives \"10 15 साल\" and \"10-15 years\".",
  ]),
  P("**Rollback:** restore the grammar backup and restart the ASR container; check out `64ecabe` and redeploy for the rest."),
  H2("14.11 Checks so far"),
  table(["Check", "Result"], [
    ["12 identical 3.4 s retries at once, RC3 unbatched", "12 of 12 identical (batched: two different transcripts)"],
    ["MPS load runs, 20 to 120 sessions (17 December)", "0 failed requests"],
    ["3 RC6 vs 2 RC6, 721 clips, batching off", "Identical transcripts at every load"],
    ["Range-with-space grammar on edgexpert (19 December)", "Deployed with a backup; दस पंद्रह साल → \"10 15 साल\" → \"10-15 years\""],
    ["Spark stack with 3 normalizers per process (since 17 December)", "Captures in this document; ITN at the final 18 ms"],
    ["MPS server fault, gateway queue, H200", "Not tested"],
  ], [4200, 4800]),
);
}

// ------------------------------------------------------------------ build
const doc = new d.Document({
  creator: "Anand Tharad", lastModifiedBy: "Anand Tharad", title: "Deployment-Services-Setup technical documentation", description: V3 ? "Release v1, release v2 and the work toward release v3" : "Release v1 and release v2",
  features: { updateFields: true },
  styles: {
    default: { document: { run: { font: BODY, size: 21 }, paragraph: { spacing: { line: 276, lineRule: d.LineRuleType.AUTO } } } },
    paragraphStyles: [
      { id: "Heading1", name: "Heading 1", basedOn: "Normal", next: "Normal", quickFormat: true,
        run: { font: BODY, size: 34, bold: true, color: "1F3864" }, paragraph: { spacing: { before: 240, after: 160 }, keepNext: true, outlineLevel: 0 } },
      { id: "Heading2", name: "Heading 2", basedOn: "Normal", next: "Normal", quickFormat: true,
        run: { font: BODY, size: 27, bold: true, color: "2E5C8A" }, paragraph: { spacing: { before: 280, after: 120 }, keepNext: true, outlineLevel: 1 } },
      { id: "Heading3", name: "Heading 3", basedOn: "Normal", next: "Normal", quickFormat: true,
        run: { font: BODY, size: 23, bold: true, color: "3D6FA8" }, paragraph: { spacing: { before: 200, after: 100 }, keepNext: true, outlineLevel: 2 } },
    ],
  },
  numbering: { config: [
    { reference: "bullets", levels: [{ level: 0, format: d.LevelFormat.BULLET, text: "\u2022", alignment: d.AlignmentType.LEFT,
      style: { paragraph: { indent: { left: 540, hanging: 270 } } } }] },
    { reference: "steps", levels: [{ level: 0, format: d.LevelFormat.DECIMAL, text: "%1.", alignment: d.AlignmentType.LEFT,
      style: { paragraph: { indent: { left: 540, hanging: 360 } } } }] },
  ] },
  sections: [{
    properties: { page: { margin: { top: 1440, bottom: 1440, left: 1440, right: 1440 } } },
    footers: { default: new d.Footer({ children: [new d.Paragraph({ alignment: d.AlignmentType.RIGHT, children: [
      new d.TextRun({ text: `Deployment-Services-Setup internal engineering reference  |  release v1 to ${V3 ? "v3 (planned)" : "v2"}  |  page `, font: BODY, size: 16, color: "8A99AD" }),
      new d.TextRun({ children: [d.PageNumber.CURRENT], font: BODY, size: 16, color: "8A99AD" }),
    ] })] }) },
    children: C,
  }],
});

const out = path.join(ROOT, "deployment-services-setup-internal-reference.docx");
d.Packer.toBuffer(doc).then((buf) => { fs.writeFileSync(out, buf); console.log("wrote", out); });
