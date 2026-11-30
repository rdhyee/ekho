#!/usr/bin/env python3
"""Speak Chinese text in Toisanese (Hoisanwa) with Ekho's Stephen Li clips.

Two engines:
  ekho   (default when ./ekho exists) - the native Ekho binary does the synthesis.
  clips  - pure fallback: look characters up in ekho-data/toisanese_list,
           concatenate the matching .gsm clips with sox. No C++ build needed.

Either way the text is first normalized: the Toisanese list is mostly simplified
characters, so any character with no entry (e.g. traditional 個) is replaced by
its simplified form (个) when that form has an entry. Characters still unknown
are reported on stderr and skipped.

Usage:
  toisanese_say.py "一二三四五六七八九十零"
  toisanese_say.py -o /tmp/out.wav --no-play "你好，我係你個仔"
  toisanese_say.py --engine clips "一二三"
  toisanese_say.py --gap 0.15 --engine clips "一 二 三"   # slower, for teaching

Missing clips: about 50 list entries have no .gsm (mostly spelling variants such as uu/aou);
see resolve(). When the text needs one, the default switches to the clips engine.

Written 2026-10-18 (arm64 rebuild). Needs: sox (brew), afplay (macOS);
optional: opencc-python-reimplemented (pip) for traditional->simplified fallback.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "ekho-data")
CLIPS = os.path.join(DATA, "toisanese")
LIST = os.path.join(DATA, "toisanese_list")
EKHO = os.path.join(ROOT, "ekho")

PUNCT_PAUSE = set("，。！？；：、,.!?;: \n\t")


def load_list():
    chars, phrases = {}, {}
    with open(LIST, encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 2 or not parts[0]:
                continue
            key, sym = parts[0], parts[1].strip()
            if key.startswith("(") and key.endswith(")"):
                words = tuple(key[1:-1].split())
                phrases.setdefault(words, sym.split("|"))
            elif len(key) == 1:
                chars.setdefault(key, sym)
    return chars, phrases


def t2s_converter():
    try:
        from opencc import OpenCC
        return OpenCC("t2s").convert
    except ImportError:
        return None


def normalize(text, chars):
    conv = t2s_converter()
    out, swapped, missing = [], [], []
    for c in text:
        if c in chars or c in PUNCT_PAUSE or c.isascii():
            out.append(c)
            continue
        s = conv(c) if conv else c
        if s != c and s in chars:
            out.append(s)
            swapped.append(f"{c}->{s}")
        else:
            out.append(c)
            missing.append(c)
    return "".join(out), swapped, missing


def symbols_for(text, chars, phrases, maxlen=4):
    """Greedy longest-phrase match, then single characters. Yields symbol or None (pause)."""
    i = 0
    while i < len(text):
        c = text[i]
        if c in PUNCT_PAUSE:
            yield None
            i += 1
            continue
        for n in range(maxlen, 1, -1):
            key = tuple(text[i:i + n])
            if len(key) == n and key in phrases:
                yield from phrases[key]
                i += n
                break
        else:
            if c in chars:
                yield chars[c]
            i += 1


# --- Missing-clip fallbacks (added 2026-11-29, chinese-study) ------------------------------
# About 50 symbols in toisanese_list have no .gsm clip, so both engines skip them silently.
# Most are spelling variants, not missing sounds:
#  - Stephen Li's vowel IPA [əu] is spelled "aou" in the clips but "uu" in some entries
#    (頭 huu22 = clip haou22). Every uu syllable checked has an aou clip.
#  - a few entries use j- where the clips use dz- (仲 jung32 = dzung32), or heing for hein.
# Syllabic m exists only as m55; other tones of 唔 (m22 etc.) are made by pitch-shifting it.
# Pitch targets in semitones relative to tone 55 (start, end); a rough guess, not measured.
TONE_SEMITONES = {"55": (0, 0), "33": (-4, -4), "22": (-6, -6), "32": (-4, -7), "21": (-6, -9)}
SLIPS = {"heing": "hein"}


def _split(sym):
    i = len(sym)
    while i and sym[i - 1].isdigit():
        i -= 1
    return sym[:i], sym[i:]


def resolve(sym):
    """Return (clip_path, semitones) for a symbol, or None. semitones is None for an exact clip."""
    def have(s):
        p = os.path.join(CLIPS, s + ".gsm")
        return p if os.path.exists(p) else None
    if have(sym):
        return have(sym), None
    base, tone = _split(sym)
    cands = []
    if "uu" in base:
        cands.append(base.replace("uu", "aou"))
    if base.startswith("j"):
        cands.append("dz" + base[1:])
    if base in SLIPS:
        cands.append(SLIPS[base])
    for c in cands:
        if have(c + tone):
            return have(c + tone), (0, 0)
    if base == "m" and tone in TONE_SEMITONES and have("m55"):
        return have("m55"), TONE_SEMITONES[tone]
    return None


def _shifted(clip, semis, td, n):
    """Write a pitch-shifted copy of clip (start, end semitones; a glide if they differ)."""
    out = os.path.join(td, f"shift{n}.wav")
    start, end = semis
    fx = ["pitch", str(start * 100)]
    if end != start:
        dur = float(subprocess.run(["soxi", "-D", clip], capture_output=True, text=True).stdout or 0.4)
        fx += ["bend", f"{dur * 0.25:.3f},{(end - start) * 100},{dur * 0.6:.3f}"]
    subprocess.run(["sox", clip, "-r", "8000", "-c", "1", "-b", "16", out, *fx], check=True)
    return out


def needs_fallback(text, chars, phrases):
    """Symbols in text that have no exact clip (the Ekho binary would skip them)."""
    return [s for s in symbols_for(text, chars, phrases)
            if s is not None and not os.path.exists(os.path.join(CLIPS, s + ".gsm"))]


def synth_clips(text, chars, phrases, out, gap, pause, speed=0):
    with tempfile.TemporaryDirectory() as td:
        silence_gap = os.path.join(td, "gap.wav")
        silence_pause = os.path.join(td, "pause.wav")
        for path, dur in ((silence_gap, gap), (silence_pause, pause)):
            subprocess.run(["sox", "-n", "-r", "8000", "-c", "1", "-b", "16", path,
                            "trim", "0", str(max(dur, 0.001))], check=True)
        parts, nosound = [], []
        for sym in symbols_for(text, chars, phrases):
            if sym is None:
                if parts:
                    parts.append(silence_pause)
                continue
            found = resolve(sym)
            if not found:
                nosound.append(sym)
                continue
            clip, semis = found
            if semis and semis != (0, 0):
                clip = _shifted(clip, semis, td, len(parts))
            if parts and gap > 0 and parts[-1] != silence_pause:
                parts.append(silence_gap)
            parts.append(clip)
        if nosound:
            print("no clip file for: " + " ".join(nosound), file=sys.stderr)
        if not parts:
            sys.exit("nothing to say")
        tempo = ["tempo", "-s", f"{1 + speed / 100:.2f}"] if speed else []
        subprocess.run(["sox", *parts, "-r", "8000", "-c", "1", "-b", "16", out, *tempo], check=True)


def synth_ekho(text, out, speed):
    cmd = [EKHO, "-v", "toisanese", "-o", out]
    if speed:
        cmd += ["-s", str(speed)]
    subprocess.run(cmd + [text], check=True, cwd=ROOT)


TRANSLATE_PROMPT = ("Translate the English into colloquial spoken Cantonese written in traditional Chinese characters, "
                    "as a Taishanese speaker would say it. Output only the Chinese, nothing else.")


def translate_english(text, model):
    """English -> written Cantonese via Simon Willison's `llm` CLI (any configured model, local or cloud)."""
    # Two llm installs live on this Mac; the pipx one (~/.local/bin/llm) has the Ollama/LM Studio plugins,
    # the pyenv one does not. Prefer the pipx one unless $TOISANESE_LLM_BIN says otherwise.
    llm = os.environ.get("TOISANESE_LLM_BIN") or (
        os.path.expanduser("~/.local/bin/llm") if os.access(os.path.expanduser("~/.local/bin/llm"), os.X_OK) else shutil.which("llm"))
    if not llm:
        sys.exit("llm not found: pipx install llm (and a model plugin such as llm-ollama)")
    r = subprocess.run([llm, "-m", model, "-s", TRANSLATE_PROMPT, text], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL)  # llm reads stdin when it is not a tty; without this it hangs
    if r.returncode != 0:
        sys.exit(f"llm failed ({model}): {r.stderr.strip()[:200]}")
    out = "".join(r.stdout.split())
    if not out:
        sys.exit(f"llm returned nothing ({model})")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("text")
    ap.add_argument("-o", "--output", default=os.path.join(tempfile.gettempdir(), "toisanese.wav"))
    ap.add_argument("--engine", choices=["ekho", "clips"], default=None,
                    help="default: ekho if built, but clips when the text needs a missing-clip fallback")
    ap.add_argument("--gap", type=float, default=0.0, help="clips engine: seconds of silence between syllables")
    ap.add_argument("--pause", type=float, default=0.3, help="clips engine: seconds of silence at punctuation/spaces")
    ap.add_argument("-s", "--speed", type=int, default=0, help="ekho engine: delta speed -50..300 (percent)")
    ap.add_argument("--no-play", action="store_true")
    ap.add_argument("--en", "--english", action="store_true",
                    help="treat TEXT as English: translate to colloquial Cantonese first (via the `llm` CLI), then speak")
    ap.add_argument("--model", default=os.environ.get("TOISANESE_LLM", "gemma4:latest"),
                    help="llm model for --en (default: $TOISANESE_LLM or gemma4:latest, a local Ollama model)")
    a = ap.parse_args()
    a.engine_set = a.engine is not None
    if a.engine is None:
        a.engine = "ekho" if os.access(EKHO, os.X_OK) else "clips"

    if a.en:
        a.text = translate_english(a.text, a.model)
        print(f"[{a.model}] {a.text}", file=sys.stderr)

    chars, phrases = load_list()
    text, swapped, missing = normalize(a.text, chars)
    if swapped:
        print("used simplified form: " + " ".join(swapped), file=sys.stderr)
    if missing:
        print("NO Toisanese entry (skipped): " + " ".join(missing), file=sys.stderr)

    if a.engine == "ekho" and not a.engine_set:
        gaps = needs_fallback(text, chars, phrases)
        if gaps:
            print("Ekho has no clip for " + " ".join(gaps) + "; using the clips engine with fallbacks",
                  file=sys.stderr)
            a.engine = "clips"
    if a.engine == "ekho":
        synth_ekho(text, a.output, a.speed)
    else:
        if not shutil.which("sox"):
            sys.exit("sox not found: brew install sox")
        synth_clips(text, chars, phrases, a.output, a.gap, a.pause, a.speed)

    dur = subprocess.run(["soxi", "-D", a.output], capture_output=True, text=True).stdout.strip()
    print(f"{a.output}  {dur} s  (engine: {a.engine})", file=sys.stderr)
    if not a.no_play:
        subprocess.run(["afplay", a.output], check=False)


if __name__ == "__main__":
    main()
