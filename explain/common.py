"""Shared bits of the explain line (說・解說影片): the script, spoken vs written text, and pinyin alignment.

An explainer is one folder with a project.py (see docs/en/explain/OVERVIEW.md) and a script in Markdown whose
narration section holds one "### chapter" heading per chapter:

    ## Narration            (or: ## 旁白)
    ### Opening | A line
    First paragraph...
    ### 1. Next chapter
    ...
    ## Images               (any next "## " heading ends the narration)
"""
import glob, json, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # run as a script: the repo root
from dreamfab.util import load_project, P, jload, jdump, run, venc, estimate, off_peak  # noqa: F401

PUNCT = "，。、：；？！「」『』〈〉《》（）—…·,.:;?!()\"' \n"

# The voice service cuts off the last moment of what it reads: most files end in the middle of the final syllable.
# So every job ends with a throwaway line after a paragraph break; that is what gets cut off. narration() leaves it
# out of the text and render.py ends the part at the pause before it. Tested with four endings of the same text: as
# written, and ending in "……", both lost the last syllable; with this line the last word was whole and followed by a
# 0.1-0.3 s pause.
TAIL = {"zh": "謝謝收看。", "en": "Thanks for watching.", "ja": "ご視聴ありがとうございました。"}


def _narration_md(proj):
    md = open(os.path.join(proj.DIR, getattr(proj, "SCRIPT", "script.md")), encoding="utf-8").read()
    m = re.search(r"^## *(?:旁白|Narration)\b.*$", md, flags=re.M)
    if not m:
        sys.exit(f"{proj.SCRIPT}: no '## Narration' (or '## 旁白') section")
    body = md[m.end():]
    return body[:re.search(r"^## ", body, flags=re.M).start()] if re.search(r"^## ", body, flags=re.M) else body


def chapters(proj):
    """[(heading, text)] of the narration in proj.SCRIPT; paragraphs joined by a blank line. Lines starting with ">"
    are a translation of the line above (bilingual subtitles, see translations()) and are not read."""
    body = "\n".join(l for l in _narration_md(proj).splitlines() if not l.lstrip().startswith(">"))
    parts = re.split(r"^### *(.+?)\s*$", body, flags=re.M)[1:]
    return [(h, "\n\n".join(p.strip() for p in s.strip().split("\n\n") if p.strip())) for h, s in zip(parts[::2], parts[1::2])]


def translations(proj):
    """{narration line: its translation} from "> " lines right under it. A script that has them gets bilingual
    subtitles: one subtitle per narration line (keep each short enough for one row), its translation under it."""
    out, prev = {}, None
    for l in _narration_md(proj).splitlines():
        s = l.strip()
        if s.startswith(">") and prev:
            out[prev] = s.lstrip(">").strip()
        prev = s if s and not s.startswith((">", "#")) else None
    return out


def asr_language(proj):
    """The recogniser's language code for the narration: RENDER["lang"] without its region (zh-TW -> zh, ja -> ja)."""
    return getattr(proj, "RENDER", {}).get("lang", "zh-TW").split("-")[0]


def tail(proj):
    """The throwaway line read after the narration of every voice job (TAIL), in the narration's language."""
    return TAIL.get(asr_language(proj), TAIL["zh"])


_pcm = {}


def pause_after(path, t, until=None, thr=-50.0, min_len=0.06):
    """The first pause in an audio file after t seconds (and starting before `until`): at least min_len s quieter than
    thr dBFS, in 10 ms steps. (start, end) in seconds, or None. Word times from the recogniser run on over a pause and
    end the last word too early, so a cut is placed by the sound itself."""
    import numpy as np, subprocess
    if path not in _pcm:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                             capture_output=True, check=True).stdout
        x = np.frombuffer(raw, np.float32)
        k = len(x) // 160
        _pcm[path] = 20 * np.log10(np.sqrt(np.mean(x[:k * 160].reshape(k, 160) ** 2, axis=1)) + 1e-9)
    db = _pcm[path]
    i, stop, need = max(0, int(t * 100)), min(len(db), int((until or len(db) / 100) * 100)), round(min_len * 100)
    while i < stop:
        if db[i] < thr:
            j = i
            while j < len(db) and db[j] < thr:
                j += 1
            if j - i >= need or j == len(db):
                return i / 100, j / 100
            i = j
        i += 1
    return None


def pauses(path, min_len=0.18, below=22.0):
    """Every pause of an audio file, as (start, end) in seconds: at least min_len s that stay `below` dB under the
    file's own speech level, in 10 ms steps, so a quiet recording and a loud one are read alike."""
    import numpy as np
    pause_after(path, 0, 0)   # loads the file's loudness steps
    db = _pcm[path]
    quiet = np.concatenate([[False], db < np.percentile(db, 95) - below, [False]]).astype(int)
    edge = np.diff(quiet)
    return [(float(a) / 100, float(b) / 100) for a, b in zip(np.where(edge == 1)[0], np.where(edge == -1)[0]) if b - a >= round(min_len * 100)]


def snap_starts(path, starts, reach=1.4):
    """Starts in seconds (of sentences or comma parts, in order) moved to the ends of pauses, each to its own pause and
    in the same order: the long pauses near the estimates win. For a voice the recogniser reads only roughly, such as
    Taiwanese through a Mandarin model, whose word times are a few tenths of a second out. A start with no pause within
    `reach` s stays where it was."""
    ps = pauses(path)
    cost = lambda t, p: abs(p[1] - t) - 0.8 * min(p[1] - p[0], 1.0) if abs(p[1] - t) <= reach else None
    best = {-1: (0.0, None)}   # last pause used -> (cost so far, (previous state, pause or None))
    trail = []
    for t in starts:
        new = {}
        for last, (c, _) in best.items():
            opts = [(last, c + reach, None)] + [(j, c + cost(t, ps[j]), j) for j in range(last + 1, len(ps)) if cost(t, ps[j]) is not None]
            for j, cc, use in opts:
                if j not in new or cc < new[j][0]:
                    new[j] = (cc, (last, use))
        trail.append(new); best = new
    out, j = [], min(best, key=lambda k: best[k][0])
    for t, step in zip(reversed(starts), reversed(trail)):
        j, use = step[j][1]
        out.append(t if use is None else float(ps[use][1]))
    return out[::-1]


def quietest(path, a, b):
    """The middle of the quietest 10 ms step between a and b seconds of an audio file, or None: where to cut when the
    voice runs straight into its throwaway TAIL with no pause at all (one quiet step between them; cutting where the
    recogniser starts the TAIL kept the first hiss of 「謝」)."""
    import numpy as np
    pause_after(path, 0, 0)   # loads the file's loudness steps
    db = _pcm[path]
    i, j = max(0, int(a * 100)), min(len(db), int(b * 100))
    return (i + int(np.argmin(db[i:j])) + 0.5) / 100 if j > i else None


def pause_before_tail(path, t, tail_at):
    """The pause between a part's last words (from t seconds) and its throwaway TAIL, which the recogniser starts at
    tail_at: the first pause of the usual length that starts before the TAIL, else the longest short one. Searching on
    to the end of the file found a pause after the TAIL instead (e22: only 40 ms before 謝謝收看 in two parts, and the
    video said 謝謝收看 twice). (start, end) in seconds, or None."""
    until = tail_at + 0.1
    gap = pause_after(path, t, until)
    if gap:
        return gap
    short = []
    while (g := pause_after(path, t, until, min_len=0.02)):
        short.append(g); t = g[1] + 0.01
    return max(short, key=lambda g: g[1] - g[0], default=None)


def tail_start(info):
    """When the throwaway TAIL starts in a part's file: the first recognised character after the text's last match
    (align()'s info), or None if nothing was heard after the text."""
    last_b = max((b + k for a, b, k in info["blocks"] if k), default=0)
    return info["asr_t"][last_b][0] if last_b < len(info["asr_t"]) else None


def spoken(text, proj):
    """What the voice reads: SAY swaps rare characters for same-sounding common ones (宓妃 -> 伏妃) so the voice model
    does not misread them. Each pair has the same length, so subtitles and timings map one to one."""
    for written, said in getattr(proj, "SAY", []):
        assert len(written) == len(said), f"SAY {written}->{said}: both sides must be the same length"
        text = text.replace(written, said)
    return text


def written(text, proj):
    """The subtitle text for spoken text (SAY undone) - only where a swap was made: the spoken text is found in the
    spoken script and the same span of the written script is returned, so a said character that also occurs on its
    own (因 for 銦, but also in 因為) stays as it is."""
    pairs = getattr(proj, "SAY", [])
    if not pairs:
        return text
    script = "\n\n".join(t for _, t in chapters(proj))
    # find the span with every character a swap touches masked out, so a text read under an older SAY list still
    # matches; SAY keeps every length, so the span maps one to one
    touched = set("".join(w + s for w, s in pairs))
    mask = lambda t: "".join("\0" if c in touched else c for c in t)
    ms, mt = mask(script), mask(text)
    i = ms.find(mt)
    if i >= 0 and ms.find(mt, i + 1) < 0:
        return script[i:i + len(text)]
    for w, s in pairs:   # not a span of the script: undo a swap only where the script has the written word in context
        j = text.find(s)
        while j >= 0:
            cand = text[:j] + w + text[j + len(s):]
            if cand[max(0, j - 3):j + len(w) + 3] in script:
                text = cand
            j = text.find(s, j + len(w))
    return text


def find_job(proj, jid):
    """The job with this id in any jobs/*.json of the project."""
    for f in sorted(glob.glob(os.path.join(proj.DIR, "jobs", "*.json"))):
        for j in jload(f):
            if j.get("id") == jid:
                return j
    sys.exit(f"no job {jid!r} in {proj.DIR}/jobs/*.json")


def narration(proj):
    """What render.py plays, in order: [dict(audio, text, more)]. proj.NARRATION lists them when a part was cut
    or patched; otherwise every /voice/clone job in jobs/voice_jobs.json, in order. dict(audio=..., sound=True) in
    NARRATION is a sound played whole between two parts (a voice sample, a line of dialogue), with no subtitles.
    more: the audio goes on after the text (the job's throwaway TAIL, or a stop_at), so render.py ends the part at
    the pause after the last word instead of at the end of the file. start_at (late): the audio has more before the
    text, so it starts at the pause before the first word: two takes of a chapter, each played where it was read
    right, are dict(audio=old, job=..., stop_at="X") followed by dict(audio=new, job=..., start_at="X").
    before / after: what the file reads before and after the text (so align_item finds the text in the right place);
    tail: the job ended with the throwaway line."""
    items = getattr(proj, "NARRATION", None)
    if items is None:
        jobs = [j for j in jload(os.path.join(proj.DIR, "jobs", "voice_jobs.json")) if j["endpoint"] == "/voice/clone"]
        items = [dict(audio=os.path.relpath(j["out"], proj.DIR), job=j["id"]) for j in jobs]
    out = []
    for it in items:
        if it.get("sound"):
            out.append(dict(audio=os.path.join(proj.DIR, it["audio"]), text="", sound=True)); continue
        job = None if it.get("text") else find_job(proj, it["job"])
        text = it.get("text") or job["fields"]["text"]
        more, tail, before, after = bool(it.get("stop_at") or it.get("more")), False, "", ""
        if job and job.get("tail") and text.endswith(job["tail"]):
            text, more, tail = text[:-len(job["tail"])].rstrip(), True, True
        if it.get("stop_at"):
            i = text.index(it["stop_at"])
            text, after = text[:i].rstrip(), text[i:]
        if it.get("start_at"):   # the rest of a re-read, after the part of the old take that was kept (stop_at)
            i = text.index(it["start_at"])
            before, text = text[:i], text[i:]
        out.append(dict(audio=os.path.join(proj.DIR, it["audio"]), text=text, more=more, stop=bool(it.get("stop_at")),
                        late=bool(it.get("start_at")), before=before, after=after, tail=tail))
    return out


def align_item(it, words):
    """align() for one narration() item: the whole text its file reads is aligned, then cut to the item's stretch. On
    its own, a stretch from the middle (start_at) matched its first name to the same name said earlier in the file,
    and played the file from the top (e07)."""
    ct, info = align(it.get("before", "") + it["text"] + it.get("after", ""), words)
    a = len(it.get("before", ""))
    return ct[a:a + len(it["text"])], info


def words_path(audio):
    return os.path.splitext(audio)[0] + ".words.json"


def needs_words(audio):
    """True when an audio file has no word timings yet, or they are older than the file (a re-read take saved over the
    old one kept the first take's timings, and its check and cut used them)."""
    w = words_path(audio)
    return not os.path.exists(w) or os.path.getmtime(w) < os.path.getmtime(audio)


def transcribe(paths, model="medium", language="zh"):
    """Word timings from faster-whisper, cached next to each audio file as <name>.words.json (language: asr_language)."""
    import numpy as np, site, subprocess
    for d in glob.glob(os.path.join(site.getsitepackages()[-1], "nvidia", "*", "bin")):   # CUDA DLLs on Windows
        os.add_dll_directory(d); os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
    from faster_whisper import WhisperModel
    try:
        m = WhisperModel(model, device="cuda", compute_type="int8_float16")
    except Exception:
        m = WhisperModel(model, device="cpu", compute_type="int8")
    for path in paths:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                             capture_output=True, check=True).stdout
        a = np.frombuffer(raw, np.int16).astype(np.float32) / 32768
        segs, _ = m.transcribe(a, language=language, word_timestamps=True, condition_on_previous_text=False)
        words = [(w.word.strip(), round(w.start, 3), round(w.end, 3)) for s in segs for w in s.words if w.word.strip()]
        jdump(dict(duration=len(a) / 16000, words=words), words_path(path))
        print(f"  {os.path.basename(words_path(path))}: {len(words)} words, {len(a) / 16000:.1f} s")


def key(ch):
    from pypinyin import lazy_pinyin
    return lazy_pinyin(ch)[0] if "一" <= ch <= "鿿" or ch == "〇" else ch.lower()


def align(text, words):
    """(start, end) seconds for every character of the spoken text (None for punctuation), and the matching blocks.
    Text and transcript are compared by pinyin, so homophones the recogniser wrote differently (and the SAY swaps)
    still line up; characters it missed are interpolated between their neighbours."""
    from difflib import SequenceMatcher
    digits = dict(zip("0123456789", "零一二三四五六七八九"))
    au, at, ac = [], [], []
    for w, s, e in words:
        cs = [digits.get(c, c) for c in w if c not in PUNCT and not c.isspace()]
        for k, c in enumerate(cs):
            au.append(key(c)); ac.append(c); at.append((s + (e - s) * k / len(cs), s + (e - s) * (k + 1) / len(cs)))
    idx = [i for i, c in enumerate(text) if c not in PUNCT]
    t = [None] * len(idx)
    blocks = SequenceMatcher(None, [key(text[i]) for i in idx], au, autojunk=False).get_matching_blocks()
    for a, b, n in blocks:
        for j in range(n):
            t[a + j] = at[b + j]
    known = [j for j, v in enumerate(t) if v]
    if not known:
        sys.exit("the transcript does not match the text at all (wrong audio file?)")
    for j in range(len(t)):
        if t[j] is None:
            p = max([k for k in known if k < j], default=None); q = min([k for k in known if k > j], default=None)
            if p is None or q is None:
                t[j] = t[p if p is not None else q]
            else:
                x = t[p][1] + (t[q][0] - t[p][1]) * (j - p) / (q - p); t[j] = (x, x)
    out = [None] * len(text)
    for j, i in enumerate(idx):
        out[i] = t[j]
    return out, dict(idx=idx, asr=ac, asr_t=at, blocks=blocks)


def lines(text, width=20):
    """Subtitle lines as (first char, end char, shown text): a line per sentence, a long one split at the comma
    nearest its middle; trailing punctuation is dropped and a short tail after a colon stays on its line."""
    out, a, i = [], 0, 0
    while i < len(text):
        if text[i] in "。？！；：\n":
            while i + 1 < len(text) and text[i + 1] in "」』〉》":
                i += 1
            out.append((a, i + 1)); a = i + 1
        i += 1
    if a < len(text):
        out.append((a, len(text)))
    res = []
    for a, b in out:
        s = text[a:b]
        if not s.strip():
            continue
        segs = [(a, b)]
        if len(s.strip()) > width:
            cuts = [a + k + 1 for k, c in enumerate(s) if c in "，、" and 6 < k < len(s) - 5]
            if cuts:
                m = min(cuts, key=lambda x: abs(x - (a + b) / 2)); segs = [(a, m), (m, b)]
        for x, y in segs:
            shown = text[x:y].strip().rstrip("，。、；：").strip()
            if not shown:
                continue
            if res and len(shown) <= 4 and len(res[-1][2]) + len(shown) <= width + 4 and text[res[-1][1] - 1] == "：":
                res[-1] = (res[-1][0], y, res[-1][2] + "：" + shown)
            else:
                res.append((x, y, shown))
    return res


def ass_time(t):
    t = max(0, t); return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


# Subtitle looks (project.py: SUBS = dict(style=..., font=..., size=...)). The user picks one: explain/sub_styles.py
# lays them side by side on the episode's own pictures. Colours are ASS &HAABBGGRR.
SUBS = {
    "outline": dict(label="白字細黑邊", fill="&H00FFFFFF", edge="&H50101010", width=2.4, shadow=1.6, spacing=2, margin=70),
    "heavy": dict(label="米白字・深棕粗邊・柔影", fill="&H00E8F4FA", edge="&H00141C26", width=3.6, shadow=2.4, spacing=3,
                  margin=64, blur=0.8),
    "gold": dict(label="米白字・深棕邊外加細金框", fill="&H00E8F4FA", edge="&H00141C26", width=3.4, shadow=0, spacing=3,
                 margin=64, blur=0.5, rim="&H0040A8D8"),
    "band": dict(label="底部柔光暗帶・米白字", fill="&H00E8F4FA", edge="&H60000000", width=1.6, shadow=0, spacing=4,
                 margin=62, band=True),
    "pop": dict(label="綜藝黃字・粗黑邊・硬陰影", fill="&H004DE1FF", edge="&H00222222", width=5.5, shadow=4, spacing=1,
                margin=44),
    "box": dict(label="白底方框・深色字（發表會）", fill="&H00111111", edge="&H00FFFFFF", width=14, shadow=0, spacing=1,
                margin=56, box=True),
}


def sub_styles(sub):
    """The ASS styles a look needs. sub: dict(style, font, size); optional margin (from the bottom) and side (left and
    right) override the look's, e.g. for a vertical Short."""
    k = SUBS[sub["style"]]
    side, margin = sub.get("side", 120), sub.get("margin", k["margin"])

    bold = -1 if sub.get("bold") else 0

    def style(name, fill, edge, width, shadow, font=sub["font"], size=sub["size"]):
        return (f"Style: {name},{font},{size},{fill},&H000000FF,{edge},&H90000000,{bold},0,0,0,100,100,"
                f"{k['spacing']},0,{3 if k.get('box') else 1},{width},{shadow},2,{side},{side},{margin},1")
    out = [style("Sub", k["fill"], k["edge"], k["width"], k["shadow"]),
           # the translation under each line (bilingual subtitles): pale gold, smaller, in its own font if given
           style("Tr", sub.get("fill2", "&H00B4DCF0"), k["edge"], k["width"] * 0.8, k["shadow"],
                 sub.get("font2", sub["font"]), sub.get("size2", round(sub["size"] * 0.72)))]
    if k.get("rim"):
        out.append(style("Rim", k["rim"], k["rim"], k["width"] + 3, 2.6))
    if k.get("band"):
        out.append("Style: Band,Arial,20,&H00000000,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1")
    return out


def sub_events(sub, subs, w, h):
    """ASS events for [(start, end, text)] in that look: a gold rim under the lettering for "gold"; for "band" a soft
    dark strip along the bottom, one per run of subtitles (pauses under 2 s keep it up)."""
    k, out = SUBS[sub["style"]], []
    blur = f"\\blur{k['blur']}" if k.get("blur") else ""
    for a, b, s in subs:
        if k.get("rim"):
            out.append(f"Dialogue: 1,{ass_time(a)},{ass_time(b)},Rim,,0,0,0,,{{\\fad(120,120)\\blur1}}{s}")
        out.append(f"Dialogue: 2,{ass_time(a)},{ass_time(b)},Sub,,0,0,0,,{{\\fad(120,120){blur}}}{s}")
    runs = []
    for a, b, _ in subs if k.get("band") else []:
        if runs and a - runs[-1][1] < 2.0:
            runs[-1][1] = b
        else:
            runs.append([a, b])
    for a, b in runs:
        out.append(f"Dialogue: 0,{ass_time(a - 0.3)},{ass_time(b + 0.3)},Band,,0,0,0,,{{\\fad(300,300)\\pos(0,0)\\p1"
                   f"\\blur45\\1a&H48&}}m 0 {h * 5 // 6} l {w} {h * 5 // 6} {w} {h + 40} 0 {h + 40}{{\\p0}}")
    return out
