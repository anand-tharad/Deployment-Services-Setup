// Builds the stakeholder edition: docs/Deployment-Services-Setup-Technical-Documentation-v1.0.docx
//   cd docs/build && npm install docx && node build_stakeholder.js
// No server names, git refs, captured transcripts or defect list: those stay in the
// internal reference (build.js). Diagrams: the *_pub variants from make_diagrams.py.
const fs = require("fs");
const path = require("path");
const { d, BODY, ROOT, H1, H2, H3, P, bullets, steps, table, code, note, figure } = require("./lib");

const DOC_VERSION = "1.0";
const DOC_DATE = "24 December 2026";
const C = [];
const add = (...xs) => xs.flat().forEach((x) => C.push(x));

// ------------------------------------------------------------------ cover
add(
  new d.Paragraph({ spacing: { before: 1400, after: 200 }, children: [new d.TextRun({ text: "Deployment-Services-Setup", font: BODY, size: 60, bold: true, color: "1F3864" })] }),
  new d.Paragraph({ spacing: { after: 120 }, children: [new d.TextRun({ text: "Real-time Hindi speech recognition and English translation for clinical consultations", font: BODY, size: 32, color: "3D6FA8" })] }),
  new d.Paragraph({ spacing: { after: 480 }, children: [new d.TextRun({ text: "Technical documentation · Release v2 (in production) and roadmap", font: BODY, size: 26, color: "5B6573" })] }),
  table(["Document control", ""], [
    ["Document", "Technical documentation, stakeholder edition"],
    ["Document version", DOC_VERSION],
    ["Date", DOC_DATE],
    ["Owner", "Anand Tharad (tharad.anand@o-health.in)"],
    ["System version described", "Release v2, in production since 16 December 2026"],
    ["Intended readers", "Management and technical leadership. Section 1 is a summary for all readers; sections 2–10 give the technical detail."],
  ], [2800, 6200]),
  new d.Paragraph({ spacing: { before: 360, after: 120 }, children: [new d.TextRun({ text: "Release history", font: BODY, size: 26, bold: true, color: "1F3864" })] }),
  table(["Release", "Date", "Status", "Focus"], [
    ["v1", "8 December 2026", "Superseded (test deployment)", "First containerized stack, one-command deployment"],
    ["v2", "16 December 2026", "In production", "Reliability under load, accuracy, fast GPU translation"],
    ["v3", "Planned", "Measured, not yet released", "Three times the concurrent sessions per server"],
  ], [1400, 2000, 2600, 3000]),
  new d.Paragraph({ children: [new d.PageBreak()] }),
  new d.Paragraph({ spacing: { after: 200 }, children: [new d.TextRun({ text: "Contents", font: BODY, size: 34, bold: true, color: "1F3864" })] }),
  new d.TableOfContents("Contents", { hyperlink: true, headingStyleRange: "1-2" }),
);

// ------------------------------------------------------------------ 1
add(
  H1("1. Executive summary"),
  P("Deployment-Services-Setup is the service behind live Hindi transcription and English translation during clinical consultations. A clinician's application streams the patient's speech to it; while the patient speaks, the application shows the Hindi text and a preview of the English translation, and when the patient stops, it receives the final Hindi transcript, with numbers as digits and punctuation, together with its final English translation."),
  P("**Release v2 has been in production since 16 December 2026.** It replaced the first release after load testing showed that translation could stall and that concurrent sessions affected each other. Every change in release v2 was adopted on measured evidence."),
  H2("1.1 Status at a glance"),
  table(["Area", "Release v2 result"], [
    ["Production status", "Live since 16 December 2026 on one GPU server."],
    ["Responsiveness", "Final transcript and translation within **0.8 s** of the speaker stopping for 95 % of turns, at up to 20 concurrent sessions."],
    ["Reliability", "**0 failed requests** when 6,374 real consultation recordings were replayed at up to 30 concurrent sessions."],
    ["Recognition accuracy", "Word error rate **2.8 points lower** than the previous production system on the same 6,374 recordings (26.8 % vs 29.6 %); **23.3 %** on 2,295 clinic recordings with human reference transcripts."],
    ["Translation completeness", "Long, multi-sentence turns translated in full: inputs losing a sentence fell from 122 of 150 to 23 of 150."],
    ["Capacity", "**20 concurrent sessions** per GPU server today; **60** measured for the next release."],
  ], [2600, 6400]),
  H2("1.2 What release v2 delivered"),
  ...bullets([
    "**Fast, stable translation:** a GPU translation engine about six times faster per request, which has not stalled under load.",
    "**Responsiveness under load:** when 20 sessions finish speaking at the same moment, the slowest results now arrive in 2.0–2.2 s instead of 4.1–5.0 s.",
    "**Accuracy:** a newer recognition model, tuned handling of the start and end of each turn, and a better-calibrated second-pass recognizer for turns the main recognizer misses.",
    "**Clinical text quality:** Hindi numbers, ranges and units written as clinicians expect, punctuation, and English numbers written as digits.",
    "**A transcript is never held back:** if a translation is late, the transcript is still delivered within 5 seconds.",
    "**Operations:** a new server is set up with one command; every request can be traced across all services.",
  ]),
  H2("1.3 Next steps"),
  ...bullets([
    "**Release v3 (planned):** three times the capacity per server, 60 concurrent sessions, with sessions beyond that queued rather than slowed. Measured: at 60 sessions, 95 % of transcripts arrive within 0.8 s with identical output (Section 9).",
    "**Target hardware:** all figures in this document come from NVIDIA GB10 servers. Capacity must be measured again on the planned production hardware (H200) before sizing.",
    "**Accuracy programme:** clinically significant errors (confused body parts, flipped negations) and rare medical vocabulary, addressed through targeted training data.",
  ]),
  H2("1.4 Points for stakeholder attention"),
  table(["Topic", "Why it matters"], [
    ["Hardware sizing", "Capacity on the production hardware is not yet measured; the session limit for production depends on it."],
    ["Data retention", "Service logs can record transcripts and translations for quality review. A retention policy is needed for patient speech in logs."],
    ["Network exposure", "The service has no built-in authentication. It must run inside a protected network, with only the gateway reachable by the client application."],
  ], [2600, 6400]),
);

// ------------------------------------------------------------------ 2
add(
  H1("2. The system in brief"),
  H2("2.1 What happens during a consultation"),
  ...steps([
    "The clinician's application opens a session and streams the patient's speech as it is spoken.",
    "While the patient speaks, the application receives the Hindi text, updated continuously, and a preview of the English translation.",
    "When the patient finishes a statement, the application marks the end of the turn.",
    "The service sends the final Hindi transcript (numbers as digits, punctuated) and the final English translation, typically within half a second to a second.",
    "The session continues with the next turn, until the application closes it.",
  ]),
  H2("2.2 Scope"),
  table(["In scope", "Out of scope"], [
    ["Live streaming Hindi speech recognition with interim and final results", "Long recorded files (handled by the separate long-form transcription service)"],
    ["One-shot transcription of a short recording", "Model training and fine-tuning"],
    ["Hindi number formatting and punctuation", "Languages other than Hindi"],
    ["Hindi-to-English translation: previews during speech, a final translation per turn", "Scaling across several servers"],
    ["Deployment on one GPU server with Docker", ""],
  ], [4500, 4500]),
  H2("2.3 Building blocks"),
  ...figure("01_system_design", "The four containers of release v2 on one GPU server."),
  table(["Component", "Role", "Uses the GPU"], [
    ["Gateway", "The single entry point for client applications. Manages sessions, combines transcripts with translations, and guarantees that a transcript is delivered even if its translation is late.", "No"],
    ["Speech recognition (ASR)", "Converts speech to Hindi text with a streaming recognizer, a second-pass recognizer for missed turns, Hindi number formatting and punctuation.", "Yes"],
    ["Translation (NMT)", "Translates Hindi to English: previews while the patient speaks, a complete translation per turn, English numbers as digits.", "Yes"],
    ["Bridge (optional)", "A test relay used during evaluation; not part of the client path.", "No"],
  ], [2200, 5600, 1200]),
);

// ------------------------------------------------------------------ 3
add(
  H1("3. How it works"),
  P("This section is for technical readers. It follows one turn from audio to final result."),
  H2("3.1 Speech recognition"),
  ...figure("02_asr_turn", "One turn in the speech recognition container."),
  ...bullets([
    "**Recognizer.** A Hindi FastConformer streaming model (fine-tuned \"model v2\") runs in two configurations. The primary uses a longer look-ahead (right context 6) for accuracy; two copies run side by side, and each new turn goes to the less busy one.",
    "**Turn boundaries.** The client marks the end of each turn. The service adds 160 ms of silence before and 80 ms after each turn, which measurably reduces words invented or lost at the edges (Section 5).",
    "**Second pass.** When the primary returns nothing for a turn that contained speech, a second configuration re-decodes the whole turn with a setting that favours emitting words. About 18 % of turns in the evaluation set used it, mostly short ones. It has a 5-second time limit.",
    "**Hindi number formatting (ITN).** Spoken numbers become digits following clinical conventions: \"दो तीन दिन\" becomes a range, not a clock time; units are abbreviated (kg, °F); ambiguous words such as एक stay words when they are not numbers. Formatting runs incrementally while the patient speaks, so the final adds almost no delay.",
    "**Punctuation.** A Hindi punctuation model adds punctuation to final transcripts. It never changes words or numbers.",
  ]),
  H2("3.2 Translation"),
  ...figure("03_translation", "Translation of a final transcript, and the gateway's time limit."),
  ...bullets([
    "**Engine.** IndicTrans2 in CTranslate2 format, 8-bit weights on the GPU. Requests from all sessions are batched together (up to 16), with separate lanes so that short turns never wait behind long ones.",
    "**Sentence splitting.** The model tends to drop the end of long inputs, so each turn is split into sentences or clauses before translation and the parts are translated together.",
    "**Reuse.** Every translated part is cached. Previews during speech fill the cache, so the final translation is usually almost instant.",
    "**Previews** are throttled (at least 5 new words and 300 ms apart) to keep the GPU free for final translations.",
    "**English numbers.** Numbers in the final translation are written as digits (\"one hundred and two\" → 102, \"two point one\" → 2.1, \"seventy two kilograms\" → 72 kg). Nothing else is changed.",
  ]),
  H2("3.3 Delivery guarantee"),
  P("The gateway waits at most 5 seconds for a final translation. If none arrives, it sends the final transcript anyway, with the translation marked as unavailable and a status that says why. A delay in translation can therefore never cost the clinician the transcript."),
  H2("3.4 Key design decisions"),
  table(["Decision", "Rationale and evidence"], [
    ["Recognizer copies run independently, without shared batching", "With shared batching, simultaneous sessions changed each other's words. Without it, 8 of 8 simultaneous copies of the same recording gave identical, correct text."],
    ["Two recognizer copies instead of one", "One copy processes its sessions one after another. At 20 sessions the 95th-percentile delay was 1.59 s with one copy and 0.22 s with two."],
    ["Silence added around each turn", "Lowered the word error rate by 2.8 points together with the new model (Section 5.1)."],
    ["Formatting and punctuation before translation", "The clinician sees the Hindi text, so it must already be correct; translation reads the same text."],
    ["GPU translation engine", "The previous engine stalled under load (one result took 157 s); the new one is about six times faster per request."],
    ["Sentence splitting before translation", "Multi-sentence inputs losing a sentence fell from 122 of 150 to 23 of 150."],
    ["5-second limit on waiting for translation", "The transcript must always reach the clinician."],
    ["Corrections only for words that do not exist", "Rules that change real words by context were tested and rejected because they misfire."],
  ], [3100, 5900]),
);

// ------------------------------------------------------------------ 4
add(
  H1("4. Releases"),
  ...figure("04_timeline_pub", "Releases and the work between them, December 2026."),
  P("Releases group work toward one goal. Settings that were tried and measured over a few days are not separate releases; they are recorded with the evidence behind the value that was kept, in the internal engineering reference."),
  H2("4.1 Release v1 (8 December 2026)"),
  P("Release v1 brought the four components together as containers, started with one command from a single configuration file, with request tracing across services. It ran on the test server only. Load testing exposed three problems that defined release v2:"),
  ...bullets([
    "With interim translations enabled, the translation engine could stall: one final translation took 157 s.",
    "Simultaneous sessions changed each other's recognized words.",
    "When 20 sessions finished speaking at once, the slowest 5 % of results took 4.1–5.0 s.",
  ]),
  H2("4.2 Release v2 (16 December 2026)"),
  table(["Area", "Change", "Measured outcome"], [
    ["Translation", "GPU engine (CTranslate2), batching, separate short and long lanes, sentence splitting, caching", "6x faster per request; up to 16 requests/s at 10 clients (was 2.9); long turns translated completely"],
    ["Recognition model", "Fine-tuned model v2 with silence around each turn", "Word error rate 26.8 % vs 29.6 % for the previous production system"],
    ["Second pass", "Re-decoding setting corrected (1.0 instead of 1.5)", "Lower error rate and fewer invented words on silence"],
    ["Concurrency", "Two recognizer copies, independent processing, faster number formatting", "20 simultaneous finishes: 2.0–2.2 s instead of 4.1–5.0 s (95th percentile)"],
    ["Number formatting", "Clinical conventions for numbers, ranges, units; spelling fixes for common non-words", "106 of 106 test cases pass; 66 of 4,383 real transcripts changed, all corrections"],
    ["English numbers", "Numbers in final translations written as digits", "On 500 real translations only numbers changed"],
    ["Gateway", "5-second delivery guarantee; optional session limit", "A late translation no longer costs the transcript"],
    ["Operations", "One-command setup of a new server", "Production was set up with it"],
  ], [1800, 3700, 3500]),
  H2("4.3 Release v3 (planned)"),
  P("Release v3 raises capacity from 20 to 60 concurrent sessions per server. Its changes are measured but not yet released; see Section 9."),
);

// ------------------------------------------------------------------ 5
add(
  H1("5. Quality and accuracy"),
  H2("5.1 Recognition accuracy"),
  P("Word error rate (WER) is the share of words that are wrong, missing or extra; lower is better. Two kinds of measurement were used:"),
  table(["Evaluation", "Recordings", "Result"], [
    ["Against the previous production system's own transcripts (relative comparison)", "6,374 consultation recordings", "Previous production 29.6 %; release v2 26.8 % (−2.8 points, 95 % confidence interval −3.3 to −2.3)"],
    ["Against human reference transcripts", "2,295 clinic recordings", "23.3 %"],
    ["Against human reference transcripts, public benchmark", "Common Voice (Hindi)", "11.6 %"],
  ], [3600, 2400, 3000]),
  P("The relative comparison isolates the effect of each change:"),
  table(["Configuration", "WER (relative)"], [
    ["Previous model, no silence around turns (previous production)", "29.6 %"],
    ["Previous model, silence around turns", "27.6 %"],
    ["New model, no silence around turns", "28.7 %"],
    ["**New model, silence around turns, corrected second pass (release v2)**", "**26.8 %**"],
  ], [6500, 2500]),
  H2("5.2 Consistency"),
  P("A recording produces the same transcript whether it is the only session or one of many: with independent processing, simultaneous copies of the same recording returned identical text in every test (8 of 8, and 25 of 25 in a repeat)."),
  H2("5.3 Text quality"),
  ...bullets([
    "**Hindi numbers:** ranges rather than clock times, \"से\" kept in \"X से Y\", digits spoken one by one joined into one number, units abbreviated except time units.",
    "**Spelling fixes:** common non-words produced by the recognizer are corrected (for example \"मोतिया बंद\" → \"मोतियाबिंद\"). Only words that do not exist are corrected; real words are never changed by context.",
    "**Punctuation:** added to final transcripts without changing words or numbers.",
    "**Translation completeness:** on 150 multi-sentence inputs, outputs missing a sentence fell from 122 to 23, and English words per Hindi word rose from 0.54 to 1.03, consistent with complete translations.",
  ]),
  H2("5.4 Accuracy priorities"),
  P("The most clinically significant errors are confused body parts (for example eye and hand) and flipped negations. Their main cause is imbalance in the training data, so they are being addressed with targeted training data rather than rules. Rare medical terms are handled the same way."),
);

// ------------------------------------------------------------------ 6
add(
  H1("6. Performance and capacity"),
  P("All measurements were made on an NVIDIA GB10 server. Latency is measured from the end of the speaker's audio to the arrival of the final transcript with its translation at the client. The 95th percentile (p95) is the delay that 95 % of turns stay within."),
  H2("6.1 Realistic traffic"),
  P("6,374 real consultation recordings replayed at their natural pace, at increasing numbers of concurrent sessions:"),
  table(["Concurrent sessions", "p95 latency", "Failed requests"], [
    ["1", "0.49 s", "0"],
    ["10", "0.40 s", "0"],
    ["20", "0.79 s", "0"],
    ["25", "1.17 s", "0"],
    ["30", "3.71 s", "0"],
  ], [3000, 3000, 3000]),
  H2("6.2 Worst case: everyone finishes at once"),
  table(["Sessions finishing at the same moment", "Release v1", "Release v2"], [
    ["10", "–", "1.1 s"],
    ["20", "4.1–5.0 s", "2.0–2.2 s"],
  ], [4000, 2500, 2500]),
  H2("6.3 Translation throughput"),
  table(["Measure", "Previous engine", "Release v2 engine"], [
    ["One 30-second turn", "3.9–4.1 s", "0.6 s"],
    ["Requests per second at 1 / 5 / 10 clients", "0.88 / 2.0 / 2.9", "5.3 / 11.3 / 16.0"],
    ["p95 at 10 clients", "6.0 s", "1.27 s"],
    ["Maximum on one GPU", "about 3 requests/s", "about 74 requests/s"],
    ["Model size on disk / GPU memory", "3.9 GB / 5.4 GB", "1.0 GB / 1.5 GB"],
  ], [3600, 2700, 2700]),
  H2("6.4 Resource use and capacity guidance"),
  ...bullets([
    "The whole stack uses about 5.5 GB of GPU memory at any load, and about 4.5 GB of system memory at 10 sessions.",
    "**Capacity guidance for release v2: 20 concurrent sessions per GB10 server.** Above that, delays grow quickly for every session.",
    "The limit is not GPU power: the GPU is only about a quarter busy at 20 sessions, because its processes take turns. Release v3 removes this limit (Section 9).",
    "Other workloads on the same GPU reduce capacity; production figures assume the server is dedicated.",
  ]),
);

// ------------------------------------------------------------------ 7
add(
  H1("7. Integration"),
  P("Client applications connect only to the gateway, over one WebSocket connection per session."),
  H2("7.1 Session flow"),
  ...steps([
    "Open `ws://<gateway>/v1/asr` and send a `session.start` message with the consultation identifier, the language (`hi-IN`) and the mode (`nemotron-streaming`).",
    "Receive `session.started` with a session identifier and a request identifier (quote it in support requests).",
    "Stream audio as binary frames: 16-bit PCM, 16 kHz, mono, as it is recorded. Do not add silence; the service does.",
    "Send `commit` at the end of each turn. Send `close` to end the session.",
  ]),
  H2("7.2 Messages to the client"),
  ...code(`{"assessment_id": "<consultation id>", "session_id": "gw-<id>", "utterance_id": 1,
 "text": "<Hindi text so far>", "translation": "<English preview>", "is_final": false}

{"assessment_id": "<consultation id>", "session_id": "gw-<id>", "utterance_id": 1,
 "text": "<final Hindi transcript>", "translation": "<final English translation>",
 "is_final": true, "raw_text": "<Hindi as spoken, before formatting>",
 "raw_translation": "<English before number formatting>", "translation_status": "ok"}`, "Interim and final results"),
  table(["Field", "Meaning"], [
    ["`utterance_id`", "Turn number within the session, from 1."],
    ["`text`", "Hindi: updated while the patient speaks; final and punctuated when `is_final` is true."],
    ["`translation`", "English: latest preview while speaking; the final translation on finals; `N/A` when none is available."],
    ["`translation_status`", "Final results only. `ok`; `no_input` (the turn had no speech); `empty` (no translation produced); `timeout` (not ready within 5 s); `error`; `unavailable` (translation service down)."],
  ], [2500, 6500]),
  P("Clients should update the display from each message, show a final result in place of its interim ones, and not display a final whose `text` is empty."),
  H2("7.3 Other interfaces"),
  table(["Interface", "Purpose"], [
    ["`GET /healthz` (gateway)", "The gateway process is alive."],
    ["`GET /readyz` (gateway)", "The gateway and both model services are ready; use for monitoring and after deployment."],
    ["Batch mode (`nemotron-batch`)", "Send a complete short recording, then `commit`; receive one final result."],
    ["`server_busy` error", "Returned when a session limit is configured and reached (planned for release v3)."],
  ], [3200, 5800]),
);

// ------------------------------------------------------------------ 8
add(
  H1("8. Deployment and operations"),
  ...figure("06_deployment_v2_pub", "Release v2 deployment (top) and the one-time setup of a new server (bottom)."),
  H2("8.1 Requirements"),
  table(["Item", "Requirement"], [
    ["Server", "Linux with one NVIDIA GPU (built and tested on NVIDIA GB10)"],
    ["Software", "NVIDIA driver, Docker with Compose v2, NVIDIA Container Toolkit"],
    ["Models", "Hindi recognition model, Hindi punctuation model, translation model (provided separately; never stored in the code repository)"],
    ["Network at installation", "Access to GitHub, PyPI and the NVIDIA container registry for the build"],
    ["GPU memory", "About 6 GB for the whole stack (release v2)"],
  ], [2600, 6400]),
  H2("8.2 Setting up a server"),
  P("A single command checks the server, copies the models, writes the server's configuration file, builds the four containers and waits until the service reports ready. It stops at the first problem and says how to fix it. Later changes are applied by editing the configuration file and running the deployment command again. Red Hat Enterprise Linux hosts are supported with Docker CE; the containers are built on each server for its own GPU architecture."),
  H2("8.3 Configuration"),
  P("Each server has one configuration file with all deployment settings: models, ports, recognition, number formatting, punctuation, translation and gateway settings. The main settings are listed in Appendix C."),
  H2("8.4 Monitoring and support"),
  ...bullets([
    "Every session receives a request identifier that is passed through all services, so a single consultation can be traced end to end in the logs.",
    "Each final result records which recognizer produced it, how long each stage took and whether the translation arrived in time.",
    "Health endpoints report readiness of the gateway and both model services.",
  ]),
  H2("8.5 Security and data handling"),
  ...bullets([
    "The service does not authenticate clients. Only the gateway should be reachable by client applications, and only inside a protected network; the model service ports are for internal use and testing.",
    "Audio is not written to logs. Transcripts and translations are written to service logs when full logging is enabled (as during evaluation); this can be switched off, and a retention policy is required.",
  ]),
  H2("8.6 Environments"),
  table(["Environment", "Purpose"], [
    ["Production", "Release v2 since 16 December 2026, serving the clinical application."],
    ["Test", "Evaluation, load testing and preparation of the next release."],
  ], [2600, 6400]),
);

// ------------------------------------------------------------------ 9
add(
  H1("9. Roadmap"),
  H2("9.1 Release v3: three times the capacity"),
  P("Release v2 serves 20 concurrent sessions per server although its GPU is mostly idle, because the GPU switches between the four model processes instead of running them together. NVIDIA Multi-Process Service (MPS) lets them run at the same time. Release v3 combines MPS with a third recognizer copy and a session limit with a queue."),
  table(["Measurement", "Release v2 configuration", "Release v3 configuration"], [
    ["45 concurrent sessions, p95 to final result", "8.3 s", "0.58 s (MPS)"],
    ["60 concurrent sessions, p95 to final transcript", "1.28 s (two copies with MPS)", "0.80 s (three copies with MPS)"],
    ["Failed requests, 20 to 120 sessions", "–", "0"],
    ["Transcripts identical across configurations", "–", "Yes (three copies vs two)"],
  ], [3600, 2700, 2700]),
  ...figure("06_deployment_v3_pub", "Planned release v3: three recognizer copies and one MPS server for all GPU processes."),
  P("**Decision taken on 18 December 2026:** production will run three recognizer copies with independent processing and MPS, accept at most 60 concurrent sessions per server, and queue sessions beyond 60. A faster shared-batching option, which reached about 75 sessions, was rejected because transcripts then depend on the load."),
  H3("Remaining work before release v3"),
  ...steps([
    "Add MPS and the third recognizer copy to the standard deployment.",
    "Add the 60-session limit and a waiting queue to the gateway.",
    "Repeat the load tests for long turns (30 seconds to 3 minutes) on a dedicated GPU, and on the production hardware.",
    "Run the full quality regression, then release and tag.",
  ]),
  H2("9.2 Beyond release v3"),
  table(["Item", "Goal"], [
    ["Production hardware (H200)", "Measure capacity and set the session limit for the target hardware."],
    ["Accuracy programme", "Reduce body-part and negation errors and improve rare medical terms through targeted training data."],
    ["Engine consolidation", "Move the service's engine changes into the maintained engine fork, and evaluate the engine rebased on the latest upstream release (equal accuracy measured: 23.28 % vs 23.29 %)."],
    ["Release traceability", "Version tags in the repository and a version string reported by the service."],
  ], [2800, 6200]),
  H2("9.3 Risks and dependencies"),
  table(["Risk", "Impact", "Mitigation"], [
    ["Capacity on production hardware not yet measured", "Session limit may be set too high or too low", "Load test on the H200 before go-live of release v3"],
    ["No session limit until release v3", "Above about 20 sessions, all sessions slow down", "Monitor concurrency; release v3 adds limit and queue"],
    ["GPU shared with other workloads", "Lower capacity and higher delays", "Dedicated GPU for production; capacity figures assume it"],
    ["Transcripts in logs", "Patient speech retained in log files", "Retention policy; disable full logging after evaluation"],
  ], [3000, 3000, 3000]),
);

// ------------------------------------------------------------------ 10
add(
  H1("10. Quality assurance and release governance"),
  H2("10.1 Quality gates for every release"),
  ...bullets([
    "Automated tests for each service and an end-to-end test of the whole stack.",
    "Recognition regression on 6,374 consultation recordings and 2,295 referenced clinic recordings, compared recording by recording with the previous release; every changed transcript is reviewed.",
    "Load test at the planned number of concurrent sessions, on the target GPU, with no other workload.",
    "Updated configuration, documentation and release notes.",
  ]),
  H2("10.2 Documentation"),
  P("This document is generated from source together with the code and updated with every release: the release history, the sections a change affects, and a release section. An internal engineering reference with full operational detail, step-by-step experiment records and the open-issue list is maintained alongside it for the engineering team."),
);

// ------------------------------------------------------------------ appendices
add(
  H1("Appendix A. Glossary"),
  table(["Term", "Meaning"], [
    ["ASR", "Automatic speech recognition: speech to text."],
    ["NMT", "Neural machine translation."],
    ["Turn (utterance)", "One statement, from the start of speech to the client's end-of-turn signal."],
    ["Interim / final result", "Text that is still being updated / the definitive text of a turn."],
    ["ITN", "Inverse text normalization: writing spoken numbers as digits."],
    ["WER", "Word error rate: wrong, missing and extra words as a share of the reference words."],
    ["p95", "95th percentile: 95 % of measurements are at or below this value."],
    ["Recognizer copy (RC6)", "One process of the primary streaming recognizer (right context 6: the longer look-ahead)."],
    ["Second pass (RC3)", "The recognizer configuration that re-decodes turns the primary missed."],
    ["MPS", "NVIDIA Multi-Process Service: lets several processes use the GPU at the same time."],
    ["CTranslate2", "The runtime used for the translation model on the GPU."],
  ], [2600, 6400]),
  H1("Appendix B. Evaluation data"),
  table(["Data", "Size", "Used for"], [
    ["Consultation recordings, 14–30 November 2026", "6,374", "Relative accuracy, load tests, regression"],
    ["Clinic recordings with human references (validation sets)", "2,295", "Absolute accuracy, regression"],
    ["Common Voice Hindi", "public set", "Benchmark accuracy"],
    ["Multi-sentence translation inputs", "150", "Translation completeness"],
    ["Number formatting test cases", "106", "Hindi ITN correctness"],
    ["Real transcripts for number formatting", "4,383", "Effect of the formatting rules"],
    ["Real translations", "500", "English number formatting"],
  ], [4600, 1500, 2900]),
  H1("Appendix C. Main configuration settings (release v2)"),
  table(["Setting", "Value", "Purpose"], [
    ["Recognition model", "Hindi FastConformer, model v2", "Speech to text"],
    ["Primary recognizer copies", "2 (3 planned)", "Concurrency"],
    ["Silence before / after each turn", "160 ms / 80 ms", "Accuracy at turn edges"],
    ["Second-pass setting and time limit", "1.0, 5 s", "Recover missed turns"],
    ["Number formatting", "On, incremental while speaking", "Digits in Hindi text"],
    ["Punctuation", "On, final transcripts", "Readable Hindi text"],
    ["Translation engine", "CTranslate2, 8-bit on GPU", "Hindi to English"],
    ["Translation batching", "Up to 16 requests, 10 ms wait, short and long lanes", "Throughput and latency"],
    ["Translation previews", "At least 5 new words, 300 ms apart", "Interim translations"],
    ["English number formatting", "On, final translations", "Digits in English text"],
    ["Wait for final translation", "5 s", "Delivery guarantee"],
    ["Session limit", "None (60 planned)", "Admission control"],
  ], [3200, 3200, 2600]),
);

// ------------------------------------------------------------------ build
const doc = new d.Document({
  creator: "Anand Tharad", lastModifiedBy: "Anand Tharad", title: "Deployment-Services-Setup technical documentation", description: `Stakeholder edition, version ${DOC_VERSION}`,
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
      new d.TextRun({ text: `Deployment-Services-Setup  |  Technical documentation v${DOC_VERSION}  |  ${DOC_DATE}  |  page `, font: BODY, size: 16, color: "8A99AD" }),
      new d.TextRun({ children: [d.PageNumber.CURRENT], font: BODY, size: 16, color: "8A99AD" }),
    ] })] }) },
    children: C,
  }],
});

const out = path.join(ROOT, `Deployment-Services-Setup-Technical-Documentation-v${DOC_VERSION}.docx`);
d.Packer.toBuffer(doc).then((buf) => { fs.writeFileSync(out, buf); console.log("wrote", out); });
