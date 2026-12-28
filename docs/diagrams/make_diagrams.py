#!/usr/bin/env python3
"""Generate the documentation diagrams as SVG (no dependencies).

    python docs/diagrams/make_diagrams.py      # writes docs/diagrams/*.svg
    powershell -File docs/diagrams/render_png.ps1   # 2x PNGs embedded in the .docx
"""
from pathlib import Path
from xml.sax.saxutils import escape

OUT = Path(__file__).resolve().parent
FONT = "Segoe UI, Helvetica, Arial, sans-serif"
INK = "#1F2A37"
MUTED = "#5B6573"
EDGE = "#4A5868"
FILL = {
    "client": ("#EEF2F7", "#8A99AD"),
    "http": ("#E6F0FB", "#3D6FA8"),
    "cpu": ("#EAF6EC", "#3F8A4E"),
    "gpu": ("#FDF0E1", "#C07A2C"),
    "store": ("#F3EDF8", "#7A5A9C"),
    "ext": ("#FFF7DA", "#B08A16"),
    "warn": ("#FCE9E9", "#B44A4A"),
    "plain": ("#FFFFFF", "#8A99AD"),
}


class Svg:
    def __init__(self, w, h, title):
        self.w, self.h, self.parts = w, h, []
        self.title = title

    def add(self, s):
        self.parts.append(s)

    def text(self, x, y, s, size=13, weight="normal", anchor="middle", color=INK, italic=False):
        style = ' font-style="italic"' if italic else ""
        self.add(f'<text x="{x}" y="{y}" font-family="{FONT}" font-size="{size}" font-weight="{weight}" '
                 f'fill="{color}" text-anchor="{anchor}"{style}>{escape(s)}</text>')

    def box(self, x, y, w, h, title, lines=(), kind="http", title_size=14, line_size=12, dashed=False):
        fill, stroke = FILL[kind]
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="{fill}" stroke="{stroke}" stroke-width="1.6"{dash}/>')
        n = len(lines)
        block = title_size + n * (line_size + 4)
        ty = y + (h - block) / 2 + title_size - 2
        self.text(x + w / 2, ty, title, size=title_size, weight="bold")
        for i, ln in enumerate(lines):
            self.text(x + w / 2, ty + (i + 1) * (line_size + 4) + 1, ln, size=line_size, color=MUTED)

    def group(self, x, y, w, h, label, kind="plain"):
        _, stroke = FILL[kind]
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="none" stroke="{stroke}" '
                 f'stroke-width="1.2" stroke-dasharray="5 5"/>')
        self.text(x + 12, y + 18, label, size=12, weight="bold", anchor="start", color=stroke)

    def arrow(self, pts, label=None, lx=None, ly=None, color=EDGE, dashed=False, anchor="middle"):
        d = "M " + " L ".join(f"{x} {y}" for x, y in pts)
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        self.add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="1.6"{dash} marker-end="url(#arrow)"/>')
        if label:
            if lx is None:
                (x1, y1), (x2, y2) = pts[-2], pts[-1]
                lx, ly = (x1 + x2) / 2, (y1 + y2) / 2 - 6
            self.text(lx, ly, label, size=11, color=MUTED, anchor=anchor)

    def save(self, name):
        head = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" height="{self.h}" '
                f'viewBox="0 0 {self.w} {self.h}" role="img" aria-label="{escape(self.title)}">'
                f'<title>{escape(self.title)}</title>'
                '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
                f'orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" fill="{EDGE}"/></marker></defs>'
                f'<rect width="{self.w}" height="{self.h}" fill="#FFFFFF"/>')
        (OUT / f"{name}.svg").write_text(head + "".join(self.parts) + "</svg>\n", encoding="utf-8")


def system_design():
    s = Svg(1000, 600, "Stack architecture, release v2")
    s.text(500, 30, "Release v2: four containers on one GPU host", size=17, weight="bold")
    s.box(20, 60, 170, 100, "Client app", ["PCM16, 16 kHz mono", "WebSocket"], kind="client")
    s.box(250, 55, 240, 110, "gateway :5020", ["host 9416, /v1/asr", "session cap (0 = off)", "final translation wait <= 5 s"])
    s.box(700, 55, 280, 110, "bridge :8200 (optional)", ["host 9415; test relay to the same", "ASR and translation ports;", "the gateway does not use it"], kind="plain", dashed=True)
    s.arrow([(190, 110), (248, 110)], "WS", 219, 103)

    s.group(20, 210, 470, 370, "container nemotron-orchestrator (GPU)", kind="gpu")
    s.box(40, 245, 205, 150, "orchestrator :8090", ["host 9413, /v1/realtime", "160 / 80 ms turn pads", "RC3 retry in-process", "(penalty 1.0, 5 s deadline)", "Hindi-Punk FP16 (ONNX)"], kind="gpu")
    s.box(265, 245, 205, 150, "RC6 x 2  :8082, :8083", ["nemo-speech serve", "right context 6, penalty 0", "batching off, 100 threads", "native Hindi ITN pool,", "incremental on partials"], kind="gpu")
    s.arrow([(245, 300), (263, 300)])
    s.arrow([(263, 340), (247, 340)])
    s.text(254, 288, "WS", size=10, color=MUTED)
    s.box(40, 420, 205, 140, "/models (ro)", ["model v2 GGUF", "(same file for RC3 and RC6)", "hindi-punk/ FP16 + tokenizer"], kind="store")
    s.box(265, 420, 205, 140, "/itn-grammars (ro)", ["hi/  or", "keep_decimal_words/hi/", "3 FARs per variant"], kind="store")

    s.group(510, 210, 470, 370, "container nmt-ct2 (GPU)", kind="gpu")
    s.box(530, 245, 205, 150, "translation service :8100", ["host 9414", "/v1/translation (WS)", "/v1/translate (HTTP)", "previews: >= 5 tokens,", ">= 300 ms apart"], kind="http")
    s.box(755, 245, 205, 150, "ct2 model server :8092", ["int8_float16, beam 5", "lanes: short 64 / long 256", "batch <= 16, wait 10 ms", "sentence chunking", "chunk cache (4096)"], kind="gpu")
    s.arrow([(735, 320), (753, 320)])
    s.box(530, 420, 205, 140, "English ITN", ["final translations only", "numbers only", "(cardinal, decimal, money,", "measure, year)"], kind="cpu")
    s.box(755, 420, 205, 140, "/models/ct2 (ro)", ["ct2_int8_v20", "+ hf_tokenizer/"], kind="store")
    s.arrow([(632, 395), (632, 418)])

    s.arrow([(330, 165), (330, 195), (142, 195), (142, 243)], "audio + commit / close (WS)", 236, 189)
    s.arrow([(430, 165), (430, 195), (632, 195), (632, 243)], "ASR text (WS) / batch (HTTP)", 540, 189)
    s.save("01_system_design")


def asr_turn():
    s = Svg(1000, 470, "One ASR turn, release v2")
    s.text(500, 30, "One turn in the ASR container (release v2)", size=17, weight="bold")
    s.box(20, 60, 160, 80, "Audio frames", ["PCM16 from gateway"], kind="client")
    s.box(220, 60, 180, 80, "+160 ms zeros", ["before the first audio", "of the turn"], kind="cpu")
    s.box(440, 60, 200, 80, "RC6 instance", ["fewest active streams", "chosen at turn start"], kind="gpu")
    s.box(680, 60, 300, 80, "partial_transcript", ["ITN applied incrementally (frozen", "prefix + tail), no punctuation"], kind="http")
    s.arrow([(180, 100), (218, 100)])
    s.arrow([(400, 100), (438, 100)])
    s.arrow([(640, 100), (678, 100)])

    s.box(20, 200, 160, 80, "commit / close", ["from client"], kind="client")
    s.box(220, 200, 180, 80, "+80 ms zeros", ["then finish()"], kind="cpu")
    s.box(440, 200, 200, 80, "RC6 final", ["blank penalty 0"], kind="gpu")
    s.box(680, 195, 120, 90, "empty?", [], kind="warn")
    s.arrow([(180, 240), (218, 240)])
    s.arrow([(400, 240), (438, 240)])
    s.arrow([(640, 240), (678, 240)])

    s.box(440, 340, 360, 110, "RC3 retry on the whole turn (pads included)", ["one encoder pass, decoded at penalty 0 and 1.0;", "1.0 wins when it has text", "deadline 5 s; past it the final goes out empty"], kind="gpu")
    s.arrow([(740, 285), (740, 338)], "yes", 756, 318)
    s.box(840, 195, 140, 90, "ITN", ["native, pooled", "(rest of the text)"], kind="cpu")
    s.box(840, 320, 140, 70, "Hindi-Punk", ["-> final_transcript"], kind="cpu")
    s.arrow([(910, 285), (910, 318)])
    s.arrow([(800, 240), (838, 240)], "no", 819, 232)
    s.arrow([(800, 420), (820, 420), (820, 265), (838, 265)])
    s.text(20, 330, "final_transcript fields:", size=13, weight="bold", anchor="start")
    rows = [("text_no_itn", "decoder output, spoken form"),
            ("text_itn", "after native ITN"),
            ("text", "after Hindi-Punk (= text_itn if it fails)"),
            ("source", "rc6_bp0 or rc3_bp1 / rc3_bp0"),
            ("retried, retry_s", "whether RC3 ran, and how long")]
    for i, (k, v) in enumerate(rows):
        s.text(30, 354 + i * 18, k, size=12, weight="bold", anchor="start")
        s.text(150, 354 + i * 18, v, size=12, anchor="start", color=MUTED)
    s.save("02_asr_turn")


def translation():
    s = Svg(1000, 430, "Translation of one final, release v2")
    s.text(500, 30, "Translation path for a final (ct2 backend, release v2)", size=17, weight="bold")
    s.box(20, 60, 170, 90, "ASR final text", ["Hindi, ITN +", "punctuation applied"], kind="client")
    s.box(220, 60, 200, 90, "Split into chunks", ["after । ? ! . ; long clauses", "(> 150 chars) after है/था…", "min 3, max 100 words"], kind="cpu")
    s.box(450, 60, 170, 90, "Chunk cache", ["LRU 4096 entries", "shared in-flight decodes"], kind="store")
    s.box(650, 60, 330, 90, "ct2 model server", ["lane by source tokens: short <= 64, long <= 256", "batch <= 16 requests, wait <= 10 ms", "finals served before previews"], kind="gpu")
    s.arrow([(190, 105), (218, 105)])
    s.arrow([(420, 105), (448, 105)])
    s.arrow([(620, 105), (648, 105)], "miss", 634, 98)

    s.box(650, 200, 330, 80, "Join parts", ["each part ends with a full stop;", "stray opening quote removed"], kind="cpu")
    s.arrow([(815, 150), (815, 198)])
    s.arrow([(600, 150), (600, 178), (700, 178), (700, 198)], "hit", 650, 171)
    s.box(400, 200, 200, 80, "English ITN", ["numbers only, finals only", "p50 0.7 ms"], kind="cpu")
    s.arrow([(650, 260), (602, 260)])
    s.box(150, 200, 210, 80, "translation_final", ["to gateway over WS"], kind="http")
    s.arrow([(400, 240), (362, 240)])

    s.box(150, 320, 450, 80, "Gateway", ["waits up to 5 s for the final translation; then sends the ASR final", "with translation \"N/A\" and translation_status \"timeout\""], kind="http")
    s.arrow([(255, 280), (255, 318)])
    s.text(650, 330, "Previews take the same chunking and cache,", size=12, color=MUTED, anchor="start")
    s.text(650, 348, "skip English ITN, and are throttled", size=12, color=MUTED, anchor="start")
    s.text(650, 366, "(>= 5 ASR tokens, >= 300 ms apart).", size=12, color=MUTED, anchor="start")
    s.save("03_translation")


def timeline(pub=False):
    s = Svg(1000, 400, "Release timeline")
    s.text(500, 30, "Releases and the work between them (December 2026)", size=17, weight="bold")
    y = 120
    s.add(f'<line x1="40" y1="{y}" x2="960" y2="{y}" stroke="{EDGE}" stroke-width="2"/>')
    marks = [(80, "3 Dec", "containers built", "plain"), (190, "5 Dec", "cleanup hook, logs", "plain"),
             (300, "8 Dec", "RELEASE v1", "http"), (520, "9-15 Dec", "experiments (folded into v2)", "warn"),
             (740, "16 Dec", "RELEASE v2", "http"), (880, "17-19 Dec", "toward v3", "gpu")]
    for x, d, t, kind in marks:
        fill, stroke = FILL[kind]
        s.add(f'<circle cx="{x}" cy="{y}" r="8" fill="{fill}" stroke="{stroke}" stroke-width="2"/>')
        s.text(x, y - 22, d, size=12, weight="bold")
        s.text(x, y + 30, t, size=12, color=MUTED if kind == "plain" else INK, weight="bold" if kind == "http" else "normal")
    s.box(30, 175, 300, 200, "Release v1" if pub else "v1 (main @ 07648db)", ["test deployment only;" if pub else "ran on spark only;", "4 containers, master YAML,", "deploy.py, generate_env.py", "native ITN + Hindi-Punk (off)", "ONNX translation, model v1", "RC6 x1 batching ON, retry 1.5"], kind="http", line_size=12)
    s.box(350, 175, 330, 200, "Release v2" if pub else "v2 (release-v2-20261216 @ 64ecabe)", ["in production from 16 Dec;" if pub else "in production (edgexpert) from 16 Dec;", "model v2, pads 160 / 80, retry 1.0", "RC6 x2, batching off, no pings", "ITN pool + incremental ITN", "ct2 + chunking + English ITN; gateway caps"], kind="http", line_size=12)
    s.box(700, 175, 280, 200, "Release v3 (planned)" if pub else "v3 (planned; not committed)", ["measured, not yet released;" if pub else "in experimentation on spark;", "ITN workers 10 -> 3,", "ranges joined by a space,", "RC3 retries unbatched;", "MPS: 45 sessions p95 8.3 -> 0.58 s;", "decided: 3 RC6 + MPS, cap 60"], kind="gpu", line_size=12)
    s.save("04_timeline" + ("_pub" if pub else ""))


def mps(pub=False):
    s = Svg(1000, 470, "MPS layout used in the tests of 17-18 December")
    s.text(500, 30, "MPS: one control daemon shared by the ASR and translation containers", size=17, weight="bold")
    s.group(20, 55, 960, 395, "GPU host (NVIDIA GB10)" if pub else "GPU host (spark-d341, GB10)", kind="plain")
    s.box(45, 95, 260, 130, "container mps-daemon", ["nvidia-cuda-mps-control -f", "user 1000:1000, --ipc=host", "image: nemotron-orchestrator", "(any image with the CUDA tools)"], kind="ext")
    s.box(45, 260, 260, 150, "/dev/shm/mps/pipe", ["CUDA_MPS_PIPE_DIRECTORY", "/dev/shm/mps/pipe-log", "(bind-mounted; a private", "directory, never the", "system default)"], kind="store")
    s.arrow([(175, 225), (175, 258)])
    s.group(360, 85, 290, 330, "nemotron-orchestrator (ipc: host)", kind="gpu")
    s.box(380, 120, 250, 70, "RC6 process 1 .. N", ["one MPS client each"], kind="gpu")
    s.box(380, 205, 250, 70, "orchestrator", ["RC3 retry + Hindi-Punk: 1 client"], kind="gpu")
    s.box(380, 290, 250, 105, "env", ["CUDA_MPS_PIPE_DIRECTORY", "CUDA_MPS_LOG_DIRECTORY", "(optional) CUDA_MPS_ACTIVE_", "THREAD_PERCENTAGE"], kind="plain", line_size=11)
    s.group(680, 85, 280, 190, "nmt-ct2 (ipc: host)", kind="gpu")
    s.box(700, 120, 240, 70, "ct2 model server", ["1 client"], kind="gpu")
    s.box(700, 200, 240, 60, "same two env variables", [], kind="plain", title_size=12)
    s.arrow([(378, 155), (330, 155), (330, 300), (307, 300)])
    s.arrow([(378, 240), (340, 240), (340, 330), (307, 330)])
    s.arrow([(698, 155), (667, 155), (667, 432), (200, 432), (200, 412)], "clients connect through the pipe", 430, 426)
    s.box(680, 295, 280, 115, "Effect", ["kernels of all clients run on the GPU", "at the same time instead of taking", "turns; RC6 2 processes + RC3 + ct2", "= 4 clients (8 with two stacks)"], kind="cpu", line_size=11)
    s.save("05_mps" + ("_pub" if pub else ""))


def deployment(release, pub=False):
    v3 = release == "v3"
    s = Svg(1000, 660, f"Docker deployment ({release})")
    s.text(500, 30, "Deployment: four containers on one GPU host (" + ("release v3, planned" if v3 else "release v2, as in production") + ")", size=17, weight="bold")
    s.group(20, 50, 960, 425, "Live traffic", kind="plain")
    s.box(40, 105, 130, 90, "Clients", ["clinician app,", "test scripts"], kind="client", title_size=13, line_size=11)
    s.box(215, 95, 170, 110, "gateway", (["public entry point", "WebSocket /v1/asr"] if pub else ["host :5020 on edgexpert", "(:9416 on spark)"]) + [ "cap " + ("60 + queue" if v3 else "0 = off")], kind="http", title_size=13, line_size=11)
    s.arrow([(170, 150), (213, 150)], "WS", 191, 142)
    s.group(420, 64, 540, 200, "container nemotron-orchestrator (host :9413)", kind="gpu")
    s.box(440, 95, 150, 150, "orchestrator", ["pads, retry policy,", "RC3 in-process,", "Hindi-Punk"], kind="gpu", title_size=13, line_size=11)
    n = 3 if v3 else 2
    for i in range(n):
        y = 95 + i * (150 // n)
        s.box(610, y, 150, 150 // n - 6, f"RC6 process {i + 1}", ["batching off"], kind="gpu", title_size=12, line_size=10)
    s.arrow([(590, 170), (608, 170)])
    s.box(780, 95, 160, 150, "native ITN", ["inside each engine;", ("3" if v3 else "10") + " normalizers", "per process"], kind="cpu", title_size=13, line_size=11)
    s.arrow([(385, 130), (438, 130)], "audio", 400, 122)
    s.group(420, 280, 540, 120, "container nmt-ct2 (host :9414)", kind="gpu")
    s.box(440, 310, 220, 75, "translation service", ["previews, finals, English ITN"], kind="http", title_size=13, line_size=11)
    s.box(680, 310, 260, 75, "ct2 model server (8092)", ["int8_float16, lanes short / long"], kind="gpu", title_size=13, line_size=11)
    s.arrow([(660, 347), (678, 347)])
    s.arrow([(300, 205), (300, 347), (438, 347)], "ASR text", 360, 340)
    if v3:
        s.box(215, 385, 170, 60, "mps-daemon", ["one server, all GPU processes"], kind="ext", title_size=13, line_size=10)
        s.text(690, 420, "RC6 x3 + orchestrator + ct2 = 5 MPS clients", size=12, color=MUTED)
    else:
        s.text(690, 420, "no MPS: the GPU switches between the 4 GPU processes", size=12, color=MUTED)
    s.box(40, 250, 130, 120, "model storage" if pub else "host /srv", ["nemotron/models", "nemotron/itn-grammars", "translation/ct2_int8_v20"], kind="store", title_size=13, line_size=10)
    s.text(105, 395, "mounted :ro,z", size=11, color=MUTED)
    s.text(105, 410, "logs :rw,z", size=11, color=MUTED)
    s.text(690, 450, "bridge (host :9415) is optional and not on the client path", size=11, color=MUTED, italic=True)

    s.group(20, 492, 960, 140, "One-time setup: python3 setup_server.py (then deploy.py --config site-<host>.yaml for changes)", kind="plain")
    steps = [("1 host checks", ["docker, compose,", "GPU, ports, disk"]),
             ("2 copy models", ["to model storage,", "resumable copy"] if pub else ["to /srv, local or", "user@host:, resume"]),
             ("3 check files", ["GGUF header, FARs,", "model.bin, tokenizer"]),
             ("4 site YAML", ["site-<host>.yaml", "from --base-config"]),
             ("5 build + start", ["deploy.py: ASR,", "NMT, bridge, gateway"]),
             ("6 wait ready", ["gateway /readyz", "probes ASR + NMT"])]
    for i, (title, lines) in enumerate(steps):
        x = 40 + i * 157
        s.box(x, 527, 140, 80, title, lines, kind="client", title_size=13, line_size=11)
        if i:
            s.arrow([(x - 17, 567), (x - 2, 567)])
    s.save(f"06_deployment_{release}" + ("_pub" if pub else ""))


if __name__ == "__main__":
    for f in (system_design, asr_turn, translation, timeline, mps):
        f()
    for release in ("v2", "v3"):
        deployment(release)
        deployment(release, pub=True)
    timeline(pub=True)
    mps(pub=True)
    print("written:", ", ".join(sorted(p.name for p in OUT.glob("*.svg"))))
