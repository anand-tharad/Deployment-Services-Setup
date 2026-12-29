# ASR TODO

## PRODUCTION: final transcript lost when translation stalls (edgexpert-d029 :5020)
Seen 2026-12-16 on clip `recording_51978_2026-12-16T05-33-01-341Z` (54 s, one long utterance), twice in a row (sessions `256c678a22e7` at 05:52 UTC, `484a7c2b5f8c` at 05:58 UTC).
- nmt-onnx: three preview requests time out after 10 s each, then "live translation stalled (repeated_failures)". No final translation is produced.
- The production gateway waits for the translation with no limit, so it never sends `is_final: true`. The client only sees the socket close: **the ASR final is lost too**. Its last partial had the full text.
- Intermittent: the same text did translate in sessions `5d56611e247f` (05:33) and `32c21bf9f287` (05:57); that final took about 5 s.
- Spark's release gateway already handles this: the final goes out after at most `GATEWAY_FINAL_TRANSLATION_TIMEOUT_S` (5 s) with an empty translation and `translation_status: "timeout"`. Spark translated this clip on ct2 without stalling.
- [ ] Ship the release gateway (final-translation timeout) to production. Needs approval.
- [ ] Find why onnx previews of long text time out on production (decode slots, preview length, queue). The ct2 backend may remove it.

## PRIORITY: body part swapped, and negation flipped

The ASR writes the wrong body part (आँख→हाथ, पीठ→पेट, दांत→हाथ, कमर→कमान) and sometimes flips "है" to "नहीं है". Both change the clinical meaning.

**Evidence (2026-12-15)**
- 6k scan (`combined_transcripts_v1_v2_bp1.csv`): eye/hand errors are swaps, a body part inserted, dropped or replaced.
  - **v2 inserts a body part 48 times (v1: 27).** 35 are v2-only; 17 of those are the first word of the clip.
  - Body part ↔ body part swaps: v1 22, v2 24 (eye↔hand, पीठ↔पेट, सिर↔सीने, कान→हाथ, दांत→हाथ, पैर→दांत).
- Frame traces on spark: `/tmp/modeleval/bp` … `bp14`. Each folder holds a `<clip>_v1.txt` / `<clip>_v2.txt` trace, plus `pad_v1.txt` / `pad_v2.txt` for 5 pad settings. `padgrid.py` runs 36 settings.

| Clip | Reference | Output | What decided it |
|---|---|---|---|
| 1795412969313-277375 | **आंख** में दिक्कत नहीं है | v2 **हाथ** में… (v1 ✓) | first word: bare ▁ 0.71 vs ▁आ 0.29, then हा 1.00 → थ |
| 1795669264412-544746 | मेरे **आंख** में दिक्कत है, दूर का **नहीं** दिख रहा | both **हाथ**; v1 drops **नहीं** ("दूर दिखता है"); v2 दूर→दूध | after मेरे: ▁ 0.90–0.92 vs ▁आ 0.08–0.10. The word is quiet (9 dB below मेरे), and "मेरे हाथ" is the grammatical (masculine) pair. v1 ▁नहीं 0.04; v2 0.85 |
| 1795589085091-838337 | कब से हो रहा है **दांत** में दर्द | both **हाथ** | ▁ then हा 0.99–1.00 (दा not in top 6) |
| 1795416126118-695674 | आपके **पीठ** की समस्या | v2 **पेट** (×2) | ▁पे 0.58 vs ▁ 0.42 (the route to प ी ठ) |
| 1795665936874-13354 | **हाथ** में दर्द है **पीठ** में दिक्कत **आई है** | both **रात** … **पेट** … **नहीं है** | रा 0.93–0.96; ▁पे 0.61–0.74; ▁नहीं 0.55–0.79 |
| 1794802341090-736244 | चोट हाथ में **लगी है** | both हाथ **नहीं** लगी है | ▁नहीं 0.78 vs ▁में 0.18 |
| 1795672596027-636827 | ये **कमर** में बहुत दिक्कत | both **कमान** | मा 0.53–0.54 vs म+र |
| 1795665944341-597538 | (पी)**ठ** में दर्द (reference cut) | v1 **पेट**, v2 पीठ | ▁पे route on v1 |
| 1795665917764-869836 | मेरे **पैर** में दर्द, नाक में दर्द है | both **दांत** में दर्द | traced in `bp2/` |
| 1795408719297-431417 | आँख में… नहीं है, आँख में… है | both **हाथ** first | listen: the second reference also says हाथ first |
| 1794801557144-474411 | **हार** नहीं है | v2 **हाथ**; v1 empty → fallback "नहीं है" | हा 0.99, थ 0.67, र 0.01; −30 dB. Probably हाथ (the session is about hands); not hernia. Listen |
| 1794801526711-597003 | जी **हां** सीने में दर्द | v2 जी **आंख** सीने में (with end pad); v1 live सीने में दर्द **नहीं** | ▁आ 0.52 vs ▁हाँ 0.03 (40 ms start pad gives हाँ); नहीं: see the end-of-stream item below |

**Cause**
- **The tokenizer gives one word of each pair a whole first piece; the other is spelled out.**

  | Word | Pieces | Word | Pieces |
  |---|---|---|---|
  | आँख | ▁आ ँ ख | हाथ | ▁ हा थ |
  | पेट | ▁पे ट | पीठ | ▁ प ी ठ |
  | कान | ▁का न | दांत | ▁ दा ं त |
  | कमर | ▁ क म र | कमान | ▁ क मा न |

  - The first-step choice (▁आ vs bare ▁, ▁पे vs bare ▁) commits to the body part before the rest of the word is heard.
  - After a bare ▁, a vowel-initial word is never seen in training, so a vowel sound becomes हा (आँख→हाथ).
- **Training imbalance:** हाथ 7,555 against आँख 682 (split over two spellings: आँख 373, आंख 309); पेट 1,914 against पीठ 870. The हा- route is also fed by हां/हाँ (5,227), so a soft "हाँ" at the start of a clip often becomes हाथ.
- **Start of clip:** many of the errors are the first word, with no left context. Some flip with start padding (पीठ at 80 ms, आँख at 160 ms), others don't (दांत→हाथ, मेरे आँख→हाथ).
- **Negation:** these sessions are mostly "X में दर्द नहीं है"; v2 prefers नहीं even where the speaker said "आई है / लगी है".
- **End of stream invents नहीं:** on 1794801526711-597003 the audio ends right after दर्द. The final flush step contains no audio, yet the model offers ▁है 0.41 and ▁नहीं 0.04–0.06 there. Live v1 emitted "दर्द **नहीं**". Offline NeMo emits नहीं at none of 36 pad settings, so the live engine's end-of-stream handling differs from Python's: this also explains words lost at the end on other clips. A word that starts in the flush step over silence should be dropped. The same rule fixes the end completions (पेट में, होती, गुलाबी के).

**Fix options (in order)**
- [ ] **Clean labels for these sessions, then fine-tune.** References cut the first word ("ठ में दर्द") and contradict each other (आँख vs हाथ). Listen to and fix the body-part rows first. Then add balanced contrast data: each body part × "में दर्द है / नहीं है / आई है", with one spelling (आँख).
- [ ] **Tokenizer:** add whole pieces for about 60 body-part and symptom words (▁हाथ ▁आँख ▁पीठ ▁पेट ▁दांत ▁कमर ▁सांस ▁घुटने …) so neither side of a pair starts with an advantage. This needs retraining.
- [ ] **160/80 padding** (already planned): it fixes the start-of-clip share. Measure body-part swaps in the 6k padding run.
- [ ] **Body-part list in `speech_contexts`:** helps against non-body words (कमर/कमान, सांस/गेस), not against swaps between two boosted parts.
- [ ] **Safety check in the orchestrator:** flag a final in which a body part or नहीं comes from a low-confidence first step (for example ▁ vs ▁आ within 0.3), so it can be shown as uncertain rather than stated as fact.

## PRIORITY: end of stream invents and loses words (live)

The last decode step runs over little or no audio. The live engine handles it differently from NeMo Python: sometimes it adds a guessed word, sometimes it loses a word that Python keeps.

| Clip | Reference | Live output | What happened |
|---|---|---|---|
| 1794801526711-597003 | जी हां सीने में दर्द | v1 सीने में दर्द **नहीं** | flush step over silence: ▁है 0.41, ▁नहीं 0.04. Python writes नहीं at 0 of 36 pad settings. **The meaning is flipped.** |
| 1795841571451-866303 | (पेट) में दर्द न… | v2 … बच्चे के **पेट में** | word cut off, then completed |
| 1795757096865-382248 | दवाई लाई तो ले | v2 … ले **गए**; v1 लग **रही** | cut-off word completed (also लाई तो→लाइट merged on one run) |
| 1795756916218-880459 | बिल्ली ने पंजा | v2 **माना**, v1 **मा** | मा(रा) cut off |
| 1795756597690-725766 | खुजली होती है | v1 **चांद**, v2 तो **चावल** | cut-off चा… completed |
| 1795753365249-608318 | पैर की नस में दिक्कत है | v2 … **गुलाबी के** | completion over the tail |
| 1795665924841-399905 | रहे | v2 रहे **होती** | completion |
| 1795841696770-675408 | मुझे टीका लगवाना है… | RC6 empty on live; fallback text | words emitted only at the final step are lost on live |
| 1795760709227-676009 | (नहीं) | empty | faint audio, plus the live end-of-stream loss |
| 1795841480372-64872 | (मेरे) डॉक्टर को दिखाना है | है missed | an 80 ms end pad recovers it |

- [ ] **Drop a final word that starts in the last ~3 steps over noise-floor energy.** Measure offline on 6k first: how many it fixes, and how many correct final words it drops.
- [ ] **Find why the live engine's end flush differs from NeMo Python** (`keep_all_outputs` on the last chunk, how the end pad is fed). Compare live and Python on the clips above.

## First-piece trap outside body parts (tokenizer)

The same mechanism as आँख→हाथ. At the first piece, a ready-made word-start piece (▁सम, ▁अ, ▁इस, ▁वो …) competes with a bare ▁ followed by spelling. The winner commits to a word before most of it has been heard.

| Clip | Meant | Output | Decision |
|---|---|---|---|
| 1795671529274-517054 | डॉग **बाइट** | both **वाइट** | bare ▁ 0.50 vs ▁ब 0.26. 2 of the 3 dog-bite mentions in 6k are wrong |
| 1795669541619-183894 | **इत्तेफाक** | v1 इस्तीफा, v2 इस्तीफाक (fallback only) | ▁इस 0.26–0.41 vs bare ▁ ≤ 0.09; इत्तेफाक ≈5 in training, इस्तीफा 223 |
| 1795840016630-911402 | **चलने** पर दर्द | v2 **चढ़ने** | a 0.36 / 0.35 tie, wrong on the spelled route |
| 1795669124612-731177 | **लक्षणों** के बारे में | v1 **मच्छरों**, v2 **अक्षरों** | ल lost (v1 ल 0.04); v2 takes ▁अ 0.60. Wrong at every pad setting. v1 is empty at ≥ 80 ms start pad |
| 1795669117258-420810 | **मोतियाबिंद** | v2 मोतिया **बंद** | ▁ब (new word) 0.47 vs ब 0.26; ि ≤ 0.28. Fixed at ≥ 160 ms pad, and by a word fix |
| 1795669098702-19411 | **नहीं** (dialect नाईं) | both **नाई** | ▁नहीं 0.21–0.28 vs bare ▁ 0.68–0.74, then ना ई. नाई = barber in training (378). Fixed by a word fix |
| 1795589254199-34544 | **एक्ने** (acne) प्रॉब्लम | both **एक में** प्रॉब्लम | after ▁एक, ् ≤ 0.03; "-ने" heard as ▁में 0.81–0.87. Wrong at every pad setting |
| 1794800137195-66871 | **उकौता** (regional: eczema) | v1 ओकोता ✓ (sounds), v2 **वो कोता** | v2: ▁वो 0.54 then ▁को 0.57. Word not in training |
| 1794800184027-497874 | **समस्या** | both **समय से** | after ▁सम: य 1.00, स 0.00; quiet. Never समस्या in 72 pad runs |
| 1794801481856-658219 | **(अ)स्थमा** ×2 (अ dropped) | v1 **समय**, समय; v2 **समय**, स्टमे | ▁अ ≤ 0.02 → ▁सम 0.82–0.99. v2's 2nd mention spells स्ट-म-े |
| 1795589144480-650875 | सांस की **मर्ज** है | v1 **वजह / वै**, v2 **मैराज** | v1 व 0.77; v2 म 0.96 → ै र ज (मर्ज 40 in training) |
| (earlier clips) | अकड़न, स्पॉट | एकड़, पार्ट | ▁एक; bare ▁ → पार्ट |

- [ ] Add these words to the tokenizer whole-piece list in the PRIORITY section: समस्या, लक्षण, अस्थमा, मोतियाबिंद, नहीं-variants. They also belong in the training and boost lists below.

## Rare and medical words (training data and boost list)

| Clip | Word | Output | Note |
|---|---|---|---|
| 1795755827821-723302, 1795755842376-670528 | सोरायसिस | रैसेस / सुरेसेस (v1), सोरेसेस / सोराइसिस (v2) | 4 in training; v2 closer |
| 1795753429148-872326 | कूल्हे | ✓ | a close call: क 0.58 vs फ 0.26 (22 in training) |
| 1795674994301-842746 | याददाश्त | या दास्ट / या दांत | split at the start; 80 ms pad fixes it (10 in training) |
| 1795672551316-969512 | सीढ़ी, उतरने | सिर में / सिर्फ, सड़ने / सामने | v2 with 80–160 ms pad gets सीढ़ी … उतारने |
| 1797307730128-849622 | सेबोरिक डर्मेटाइटिस (seborrheic dermatitis) | सेपोरिस जिसमें डाइटिस / डायट्री | 0 in training (no डर्मेटाइटिस in any spelling); सेबो→सेपो (प 0.55 vs ब 0.13), डर्म→जिसमें (18,799 in training). Correct phrase 17–23 nats below the output (`bp16`). Needs data or boosting; outputs vary, so no word-fix rule |
| 1795672596027-636827 | कमर, सांस | कमान, गेस | see PRIORITY |
| 20261215_115342_51891 | मायस्थेनिया ग्रेविस (myasthenia gravis) | माइस्तनिया ग्रवि से (RC6), माइस्तियां ग्रविता (RC3) | 0 in training, any spelling. स्थ P=0.008 vs स्त 0.61; not in beam-32. Correct phrase 4.9 below the output; माइस्तेनिया ग्रेविस scores best |
| 20261216_123902_52020, 20261216_123912_52020 | हायटस हर्निया (hiatus hernia) | हाईटेस/हाईटेक हर्निया/सर्निया; हाइटस हाइट | 0 in training (हर्निया 9). Flips with the 160 ms pad (gap 0.64 unpadded, 2.98 padded). Word fixes added for the non-words (हाईटेस, हाइटस… → हायटस, सर्निया → हर्निया), but हाईटेक is a real word, and the translator renders हायटस alone as "hives": needs ASR and translation training data |
| 1794800155383-694909 | खुजलाहट | v1 जुलाहट, v2 गुलाहट | "खुज" falls inside one 80 ms frame; v2 ज 0.26 vs blank 0.73. Only a 320 ms pad recovers it (16 in training). v2 also has करते हैं for करती है (ते 0.68 / ती 0.27), because the feminine subject was lost |
| 1795675252975-296572 | साल | साद | pronunciation; साल has no whole piece |

**Word boosting measured (2026-12-16).** v2, 160/80, sent straight to the engine in test container `nemotron-orchestrator-v2pad` on .35. The baseline is the same path unboosted: 27.07% WER vs col3. Outputs are in `~/ASR_new/frame_debug_v2_blanks/eos/boost*`.
- **How the engine does it:** `speech_contexts` builds a token prefix tree. Each step adds `alpha × score` to tokens that continue a phrase, and the first piece of every phrase is raised at the start of **every** word. Blank vs non-blank is decided before the boost, so a word the model skips can't be rescued (समस्या, खुजलाहट). One strength per request, clamped to 5.
- **22 medical words:**

  | Boost | WER change | Better / worse clips |
  |---|---|---|
  | 0.5 | +0.18 | 119 / 195 |
  | 0.75 | +0.60 | 152 / 349 |
  | 1.0 | +1.35 | 177 / 552 |

  - 488 of the 557 clips changed at 0.5 contain no boosted word.
  - **Cause:** 18 of the 22 words start with a bare ▁ piece. Boosting raises bare ▁ at every word start, which favours the spelled route: "आंख में चोट लगी" → "हाथ में चोट लगी".
- **Only the 4 words with a real first piece** (बवासीर, अकड़न, एक्ने, अस्थमा), boost 0.75: 85 clips changed, WER +0.04 (noise). The leftover damage comes from the same mechanism on ▁ब / ▁अ (बहुत → बढ़ती, अक्कर → अकड़न).
- **Target fixes when boosted** (39-clip set): डॉग बाइट, सोरायसिस, मर्ज, एलर्जिक, उतरने, creatinine on 5 clips. Never fixed: लक्षणों, समस्या, आँख after मेरे.
- [ ] **Engine change, then re-measure:** no boost on the root step (the first piece of a phrase), only on continuations, as a `boosting_min_depth` option. For phrases starting with bare ▁, start at depth 3. Test in a separate container, never on live.
- [ ] Don't enable `speech_contexts` in the orchestrator until that change measures neutral or better on 6k.

- [ ] **Boost and training list:** creatinine, सर्वाइकल, एलर्जिक, बवासीर, नजला, सरसराहट, एड़ी, हिचकी, अकड़न, सोरायसिस, कूल्हे, याददाश्त, डॉग बाइट, लक्षण, समस्या, मोतियाबिंद, एक्ने / मुंहासे / पिंपल, खुजलाहट, अस्थमा / दमा (including स्थमा spoken without the अ), मर्ज, उकौता / दाद / खाज, plus the body parts.

## Start of clip, padding, and blank lock-in

- **Blank lock-in on loud speech:** 1795757078183-727746 (गांठ). RC6 is empty and 80 ms of padding fixes it.
- **Padding can also empty a clip:**
  - 1795669124612-731177: v1 is empty at ≥ 80 ms.
  - 1794800184027-497874: empty at most of the 36 settings.
  - 1794801557144-474411: v1 is empty at every setting.
  - The 160/80 run must count text→empty as well as empty→text.
- **First word fixed by padding:** पेट (1795841571451, 80 ms), सीढ़ी (1795672551316), याददाश्त (1795674994301), हां (1794801526711, 40 ms; v2 80–240 ms).
- **Not fixed by any padding:** दांत→हाथ, मेरे आँख→हाथ, समस्या, लक्षणों, एक्ने, अस्थमा.
- **Onset lost:** 1795839823268-245244, बहुत→रात (the ब onset is missing).
- **Onset lost, word split:** 1797308023899-841502, धूम्रपान → पंख/पंच/डे पांच (spark `bp15`, `score_alt2.py`). Speech from 240 ms, but blank ≥ 0.996 until 640 ms; "…पान" is heard (प 0.81, ा/न 1.00 given धूम्र), the cost is ▁ 0.001, ध 0.004, ू 0.10. The correct sentence scores about 16 nats below the output (RC6 and RC3, with and without 160/80). No padding setting gives ध. Training has 47 utterances with the word, mostly "धूम्रपान निषेध" sign descriptions and read news; none conversational, 5 sentence-initial.
- **Faint clips:** 1795760500051 (हां कुछ), 1795760516030 (नहीं ✓), 1795760554919 (काटी). Empty or barely audible.

## Fallback (penalty 1.0) invents words on murmur

The penalty stays at 1.0 (user decision). These outputs exist only because the primary was empty:

| Clip | Reference | Output |
|---|---|---|
| 1795674854100-711935 | बलगर | v1 **दर्द होता है** |
| 1795754730689-777816 | (nothing) | v2 **एक मिरा नहीं है**: an invented negation |
| 1795669541619-183894 | इत्तेफाक | इस्तीफा |
| (earlier) | murmur | हाथ में दिक्कत आंतरिक |

- [ ] **Confidence guard:** accept a fallback word only if its pre-penalty probability is at least about 0.3. Measure on the 6k set first.

## Fallback retry: deadline vs turn length

When RC6 returns an empty final, `live_session.py` re-decodes the whole turn with RC3 (penalty 0, then 1.0) within `retry_deadline_s` = 5 s. Past the deadline the final goes out empty. 17.6% of finals take this path (1,123 of 6,374, mostly ~3 s clips).

Measured on spark-d341, 2026-12-17, RC3 `batching=False`, GB10, noise audio so the retry always runs:
- One retry costs about 15 ms per second of audio: 60 s → 0.89 s, 180 s → 2.64 s, 300 s → 4.45 s. One retry alone reaches 5 s at about 335 s.
- Concurrent retries run one at a time and finish together, so the cost adds: 4 × 36 s → 2.1 s, 4 × 60 s → 3.7 s, 8 × 36 s → 3.9–4.4 s. The deadline is reached at about 330 s of audio being retried at once.
- A long retry therefore slows every short retry running beside it. Raising the deadline lets that delay grow; a final waits up to the deadline.

- [ ] Decide: keep 5 s and skip the retry (or retry only the last ~30 s) for turns over ~60 s, so a long blank turn cannot push short retries past the deadline. Long blank turns are mostly silence or noise, where penalty 1.0 tends to invent words.
- [x] Ship RC3 `batching=False` (`asr/orchestrator/pipeline.py`). In production since 2026-12-29. The SDK default `batching=True` mixed concurrent retries: 12 identical 3.4 s retries gave 3× "हां पुतिया बीम है।" and 9× "पुतिया बीम है।"; with `batching=False`, 12/12 identical.

## v2 commits earlier than v1

- 1795837842288-956125: चढ़त → v2 **चढ़ा तो**.
- 1795753727866-969991: सीधे **वाली** → v2 सीधे **हरी** (व→ह onset).
- 1795840016630-911402: चलने → v2 **चढ़ने**.
- On the other side, v2 keeps negations that v1 drops (1795669264412).

## Post-processing word fixes (ITN grammar, `word_fixes.tsv`)

These rules are in the Hindi ITN grammar (fork branch `itn-number-context-fixes`, local, not pushed); they ship as a new `post_process.far`. The rationale is in `asr/WORD_FIXES.md`. On the 6k set they change 11 outputs, and all 11 are corrections.

- **Done:**
  - मोतिया बंद → मोतियाबिंद
  - ब्लेड प्रेशर → ब्लड प्रेशर
  - आँखी / आंखी / आखि / अंखी → आँखों / आँखें
  - नाई (है) → नहीं (है)
- [ ] **Waiting for approval:**
  - डॉग / कुत्ते ने वाइट → बाइट
  - साद → साल
  - "दूध का/की नहीं दिख" → दूर का/की
  - "अक्षरों / मच्छरों के बारे में" → लक्षणों
  - "सांस की मैराज" → मर्ज
  - ओकोता / उकोता / "वो कोता हो गया" → उकौता
  - गुलाहट / जुलाहट / उजलाहट → खुजलाहट
  - स्टमे / स्टमा / स्तमा / स्थमा / अस्टमा / अस्थमे → अस्थमा
  - "समय की बीमारी" → "अस्थमा की बीमारी"
- **Rejected as unsafe:**
  - आग → आँख in eye contexts (2026-12-16): rejected by the user as too vague; context rules on a real word can misfire. Fix needs training data with आख/आक. Clip 1797317348558-873638 (`bp17`): ग 0.57 vs ख 0.00, आँख 2.4 nats behind.
  - "एक में प्रॉब्लम" → एक्ने
  - "समय से" → समस्या
  - "समय की दवा" → अस्थमा
  - In each case the wrong form is also a real phrase.
- [ ] Push to spark, rebuild the orchestrator, and turn the flag on for testing (live untouched).
- [ ] **Translation glossary** for regional words the ASR may now emit: उकौता → eczema / skin rash, मर्ज → disease.

## ITN: standalone आधा / डेढ़ become fractions

- 1795760627640-332457: "ओरिजिनल आधार" (v2 hears आधा) becomes "1/2". In 5 rows across the 6k set, standalone आधा / डेढ़ become 1/2 or "1 1/2".
- This breaks the convention that ambiguous standalone words stay as words.
- [ ] Convert only when a number or unit context follows (डेढ़ साल, आधा घंटा).

## Labels to fix or listen to

- आग in place of आँख (old hi ASR): 1794891563138-730509 (आँख बनवानी), 1795494738565-42727 (आँख में जलन … आँख में), 1795579337310-860626 (हमारी आँख में दिक्कत); 1795068534618-791863 is probably "बुखार रात में".

**References that are wrong or incomplete** (score these against corrected text):
- 1795758700962 सूजी / बलगंदी (should be सूखी / बलगम भी)
- 1795839823268 दिलों (should be दिनों), and दो तीन is missing
- 1795753727866 सीने (should be सीधे)
- 1795841480372: मेरे is missing
- 1795669264412: the second half is missing
- 1795669117258 "शक्म" (should be आँख में)
- 1795665944341 / 1795665951873 / 1795757078183 / 1795753429148: the first word is cut ("ठ में", "ले के नीचे")
- 1795755834662: empty reference, while v1 has "नहीं"

**Listen to decide:**
- 1795408719297, 1795412969313: eye vs hand
- 1795669124612: थोड़ा vs पूरा (four systems say पूरा)
- 1794800155383: whether "लगाएंगे" is background speech
- 1794801557144: हार vs हाथ
- 1795589254199: acne
- 1795674846456-336835: कानून बता (the primary is empty at every pad setting; the live v2 fallback gives "पैर खाने का कारण बता")

## क्रेडिट decoded in place of creatinine

The ASR writes क्रेडिट where the speaker said creatinine.

**Evidence (2026-12-15)**
- Test set: 6,374 files from `nov14_30`; results in `combined_transcripts_v1_v2_bp1.csv`.
- क्रेडिट appears in 4 rows for v1 and v2. In all 4 the reference has creatinine.
- Kidney is not affected: किडनी is decoded correctly whenever it is spoken. In one row the output reads "क्रेडिट किडनी इशू", but the reference is "क्रैक्ट्रिन किडनी इशू", so only the creatinine was replaced.

| Reference | v2 output |
|---|---|
| क्रेटाइन बढ़ गया है | क्रेडिट बढ़ गया है |
| क्रेडिन बढ़ा हुआ है | क्रेडिट बढ़ा हुआ है |
| फीवर क्रैक्ट्रिन थ्री पॉइंट सेवन | (v1) फीवर क्रेडिट थ्री वन सेवन |

**Cause**
- In the training data (1.03M utterances, offline-augmented copies excluded):
  - क्रेडिट appears 2,809 times, mostly "क्रेडिट कार्ड" (Respin: 2,589);
  - creatinine (क्रिएटिनिन / क्रिएटिन) appears 4 times;
  - किडनी appears 203 times.
- The model hears "क्रेट-" and completes it as the only familiar word with that sound. ट and ड are hard to tell apart in fast speech.
- The tokenizer gives neither word an advantage: both split into small pieces.
- The labels have no fixed spelling for creatinine. The test references spell it 18 ways across about 25 mentions (क्रिटन, क्रैक्ट्रिन, क्रेटाइन, क्रेडिन, क्रिएटेनिन …).

**Fix options**
- [ ] **Training data (the real fix).** Pick one spelling (e.g. क्रिएटिनिन) and apply it across the ohealth labels. Add a few hundred creatinine utterances.
- [ ] **Audit other medical terms.** Count each term in the training data the same way, to find words the model has barely seen. Start with rare terms that sound like common words: see the अमावसाइकल section below.
- [ ] **Word boosting at decode time.** nemo-speech supports it for cache-aware RNNT: realtime `session.update` takes `speech_contexts: [{"phrases": [...], "boost": N}]`. The orchestrator does not send it yet.
  - Wire in a medical phrase list (क्रिएटिनिन, किडनी, डायलिसिस …).
  - Test all 6k files in a temporary container on spark, leaving live untouched. Check WER overall and on the creatinine rows.
- [ ] **Text rule (last resort).** Rewrite क्रेडिट as the creatinine spelling in this medical setting. It fixes only this one word, and it would wrongly change any real mention of credit.

## अमावसाइकल decoded in place of "एम सर्वाइकल" (I am cervical)

The model ran "am" and "cervical" together into one wrong word.

**Evidence (2026-12-15)**
- 1 row in the 6,374-file set: `recording_49158_2026-11-16T07-28-04-316Z.wav`.
- Reference: "येस ई एम है सर्वाइकल एज वेल एस् स्पोलाइटिस".
- v1, v2 and the current deployment all output "यस अमावसाइकल …".

**Cause.** Training data counts:

| Word | Times in training |
|---|---|
| सर्वाइकल | 24, plus 3 other spellings |
| साइकिल / साइकल | about 4,500 |
| अमावस्या | 65 |
| "आई/एम सर्वाइकल" as a phrase | 0 |

- Spoken fast, "am-cervical" sounds like "अम-अव-साइकल". The "-vical" ending matches the far more frequent साइकल, and the start borrows from अमावस्या.
- Same pattern as क्रेडिट: a rare medical term is replaced when a common word sounds similar. स्पोंडिलाइटिस appears only once in training, yet v2 decoded it correctly; it has no common look-alike.

**Fix options.** The same as for क्रेडिट:
- [ ] Add सर्वाइकल (and code-mixed "I am cervical"-style phrases) to the training data.
- [ ] Include सर्वाइकल in the word-boosting phrase list.
