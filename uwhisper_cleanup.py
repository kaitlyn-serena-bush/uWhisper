"""Optional clean-up layer for uWhisper: turns the verbatim transcript into the text
the speaker would have typed.

Three levels (whisper setting "polish"):
  off    paste the transcript as Whisper wrote it
  light  rules only: drop hesitation fillers (um, uh) that aren't deliberate, stretch
         words the speaker dragged out ("hellooo"), mark very strongly stressed words
  smart  the same cues, but a local language model (Gemma via Ollama) does the
         rewriting: punctuation, which fillers to keep, *italics* / **bold** for stressed
         words. Falls back to "light" when Ollama isn't running or the answer looks wrong.

The acoustic cues come from the audio itself: for every word Whisper timed, how long it
really lasted (Whisper's word timestamps cut stretched words short, so the end is pushed
forward along the loudness envelope), how loud it peaked, and its pitch, each compared
with the words around it. Nothing leaves the PC.
"""
import json
import re
import time
import urllib.request

import numpy as np

DEFAULTS = {
    "polish": "off",            # off | light | smart
    "emphasis": "markdown",     # markdown (*italics* / **bold**) | caps | off
    "llm_model": "gemma4",      # Ollama model for "smart"; any installed model is used if missing
    "ollama_url": "http://localhost:11434",
}
LEVELS = ("off", "light", "smart")

SR = 16000
HOP = 160           # 10 ms frames
WIN = 400           # 25 ms analysis window

FILLERS = {"um", "uh", "er", "erm", "mm", "umm", "uhh", "uhm"}
# Words that are not stressed for emphasis however loud they come out.
FUNCTION_WORDS = {"the", "a", "an", "and", "or", "but", "so", "to", "of", "in", "on", "at", "for",
                  "it", "its", "it's", "is", "are", "was", "were", "be", "i", "i'm", "i've", "i'd",
                  "you", "we", "they", "he", "she", "that", "this", "these", "those", "with", "as",
                  "if", "then", "than", "like", "just", "my", "your", "our", "me", "us", "do", "did",
                  "don't", "doesn't", "can", "can't", "will", "would", "could", "should", "have",
                  "has", "had", "not", "no", "yes", "yeah", "okay", "ok", "well"}
# Short words people do hold on purpose ("sooo", "nooo"); other function words that come
# out long ("iiis", "the...") are hesitation.
HOLDABLE = {"so", "no", "oh", "yes", "yeah", "wow", "ooh", "whoa", "hey", "go", "yay", "aw", "aww", "ugh"}
# When a filler between commas goes, the comma before it goes too if that word can't end
# a phrase ("the, um, emotion" -> "the emotion"); otherwise it stays ("One, um, well" -> "One, well").
NO_COMMA_AFTER = {"the", "a", "an", "to", "of", "in", "on", "at", "for", "with", "and", "or", "but",
                  "i", "you", "we", "they", "he", "she", "it", "it's", "is", "was", "are", "were",
                  "my", "your", "our", "their", "that's", "there's", "what", "which", "if", "when",
                  "because", "than", "as", "by", "from", "about", "into", "be", "very", "really"}
# A filler right after one of these is being mentioned, not said: "capture the uh".
QUOTERS = {"the", "a", "an", "that", "this", "those", "these", "say", "said", "says"}
STRESS_LIGHT = 2.5      # z-score mix above which "light" marks a word (very conservative)
STRESS_STRONG = 1.8     # clearly shouted: written as **bold** / CAPITALS before the model sees it
STRESS_SMART = 1.0      # milder candidates: tagged as hints for the language model
LOUD_STRONG = 2.0       # peak loudness vs. the words around it (x2 = +6 dB): a raised voice
LOUD_HINT = 1.5         # noticeably louder (+3.5 dB): a hint for the model
STRETCH_RATIO = 3.0     # voiced length per letter vs. neighbours
STRETCH_MIN_S = 0.9     # and at least this long in absolute terms
FILLER_HOLD_S = 1.0     # an "uhhhh" held this long was meant (fillers are long per letter anyway)

_SPLIT = re.compile(r"^(\s*)(.*?)([.,!?…:;\"')]*)$", re.S)  # leading space, word, punctuation


def _parts(text):
    return _SPLIT.match(text).groups()


def _core(text):
    return re.sub(r"[^a-z']", "", text.lower())


# --------------------------------------------------------------------------- acoustic cues

def _f0(frame, floor):
    """Crude pitch of one 25 ms frame by autocorrelation; 0 when unvoiced."""
    x = frame - frame.mean()
    if len(x) < WIN or np.abs(x).max() < floor:
        return 0.0
    ac = np.correlate(x, x, "full")[len(x) - 1:]
    lo, hi = SR // 350, SR // 70
    if hi >= len(ac) or ac[0] <= 0:
        return 0.0
    k = lo + int(np.argmax(ac[lo:hi]))
    return SR / k if ac[k] > 0.5 * ac[0] else 0.0


def _local_z(values, half=12):
    """z-score of each value against the (non-zero) values up to `half` words either side."""
    v = np.asarray(values, dtype=float)
    out = np.zeros(len(v))
    for i in range(len(v)):
        w = v[max(0, i - half): i + half + 1]
        w = w[w > 0]
        if len(w) > 3 and v[i] > 0:
            out[i] = (v[i] - np.median(w)) / (w.std() + 1e-9)
    return out


def word_cues(audio, words):
    """Per-word acoustic measurements.

    `words`: [(text, start, end)] as Whisper timed them; `text` keeps its leading space
    and punctuation so "".join(texts) is the transcript.
    Returns a list of dicts with text, core (letters only, lower), start, end, dur
    (voiced length in s), stress (z-score mix of loudness, pitch and length) and
    stretch (voiced length per letter relative to the words around it).
    """
    audio = np.asarray(audio, dtype=np.float32)
    n = max(0, (len(audio) - WIN) // HOP + 1)
    blank = [dict(text=t, core=_core(t), start=s, end=e, dur=max(0.0, e - s), wdur=max(0.0, e - s),
                  n=max(1, len(_core(t))), rms=0.0, f0=0.0, stress=0.0, stretch=1.0, loud=1.0)
             for t, s, e in words]
    if n < 10 or not words:
        return blank
    cs = np.concatenate([[0.0], np.cumsum(audio.astype(np.float64) ** 2)])
    starts = np.arange(n) * HOP
    env = np.sqrt((cs[starts + WIN] - cs[starts]) / WIN)
    floor = max(float(np.percentile(env, 10)) * 4, 0.002)

    cues = []
    for w, (text, start, end) in enumerate(words):
        i = max(0, min(n - 1, int(start * SR / HOP)))
        j = max(i + 1, min(n, int(end * SR / HOP)))
        # Push the end forward while the voice keeps going (allowing 60 ms dips), so a
        # dragged-out word isn't cut short by Whisper's timestamp - but never into the
        # next word.
        cap = n if w + 1 == len(words) else min(n, int(words[w + 1][1] * SR / HOP) + 5)
        k, quiet = j, 0
        while k < cap and quiet < 6:
            quiet = quiet + 1 if env[k] < floor else 0
            k += 1
        j = max(j, k - quiet)
        voiced = [f for f in (_f0(audio[m * HOP: m * HOP + WIN], floor) for m in range(i, j, 2)) if f > 0]
        core = _core(text)
        cues.append(dict(text=text, core=core, start=start, end=j * HOP / SR,
                         dur=(j - i) * HOP / SR, wdur=max(0.0, end - start), rms=float(env[i:j].max()),
                         f0=float(np.median(voiced)) if voiced else 0.0,
                         n=max(1, len(core))))
    per_letter = [c["dur"] / c["n"] for c in cues]
    zr, zf, zd = (_local_z([c["rms"] for c in cues]), _local_z([c["f0"] for c in cues]),
                  _local_z(per_letter))
    for i, (c, a, b, d) in enumerate(zip(cues, zr, zf, zd)):
        c["stress"] = round(0.4 * a + 0.4 * b + 0.2 * d, 2)
        # Stretch is a ratio, not a z-score: how many times longer per letter than the
        # typical word nearby.
        near = [per_letter[m] for m in range(max(0, i - 12), min(len(cues), i + 13)) if per_letter[m] > 0]
        c["stretch"] = round(per_letter[i] / (float(np.median(near)) + 1e-9), 1) if near else 1.0
        loud = [cues[m]["rms"] for m in range(max(0, i - 12), min(len(cues), i + 13)) if cues[m]["rms"] > 0]
        # Loudness is a ratio too: how many times louder at the peak than the typical word
        # nearby. (A z-score shrinks when the speaker varies a lot, which is exactly when
        # volume matters.)
        c["loud"] = round(c["rms"] / (float(np.median(loud)) + 1e-9) if loud else 1.0, 2)
    return cues


def is_stretched(cues, i):
    c = cues[i]
    if c["stretch"] < STRETCH_RATIO or c["dur"] < STRETCH_MIN_S or c["n"] < 2:
        return False
    if c["core"] in FILLERS or (c["core"] in FUNCTION_WORDS and c["core"] not in HOLDABLE):
        return False
    # A word dragged out right before a filler is hesitation ("improoove the, uh"), not
    # emphasis; a held word before a pause and a fresh sentence ("hellooo. Like,") is.
    for nxt in cues[i + 1: i + 3]:
        if nxt["core"] in FILLERS and nxt["start"] - c["end"] < 1.0:
            return False
    return True


def is_stressed(c, threshold):
    return c["stress"] >= threshold and c["n"] >= 3 and c["core"] not in FUNCTION_WORDS


def emphasis_level(c):
    """'strong' for a raised voice, 'hint' for a word that merely stands out, else None."""
    if c["n"] < 3 or c["core"] in FUNCTION_WORDS:
        return None
    loud = c.get("loud", 1.0)
    if loud >= LOUD_STRONG or c["stress"] >= STRESS_STRONG:
        return "strong"
    if loud >= LOUD_HINT or c["stress"] >= STRESS_SMART:
        return "hint"
    return None


def tag_words(cues, emphasis="markdown", threshold=STRESS_SMART):
    """The transcript as the language model gets it. What the audio shows for certain is
    already written the way a person types it, because the model keeps text it sees but
    often ignores instructions about tags: a held word is stretched ('hellooo'), a shouted
    one is **bold** (or CAPITALS), a filler the speaker meant is quoted ('capture the
    "uh"') or stretched ('uhhhh'). Milder stress is only a hint: 'really[stressed]'."""
    out = []
    for i, c in enumerate(cues):
        text = c["text"]
        if c["core"] in FILLERS:
            if deliberate_filler(cues, i):
                if c["dur"] >= FILLER_HOLD_S:
                    text = stretch_word(text, 4)
                else:
                    lead, body, tail = _parts(text)
                    text = f'{lead}"{body}"{tail}'
        else:
            level = emphasis_level(c) if emphasis != "off" else None
            if is_stretched(cues, i):
                text = stretch_word(text, c["stretch"])
            if level == "strong":
                text = emphasize(text, emphasis, strong=True)       # raised voice (maybe held too)
            elif level == "hint" and not is_stretched(cues, i):
                lead, body, tail = _parts(text)
                text = f"{lead}{body}[stressed]{tail}"
        out.append(text)
    return "".join(out).strip()


# --------------------------------------------------------------------------- rules ("light")

def stretch_word(word, ratio):
    """'hello' x4 -> 'hellooo': repeat the last vowel run."""
    extra = min(5, max(2, int(ratio) - 1))
    lead, body, tail = _parts(word)
    vowels = list(re.finditer(r"[aeiouyAEIOUY]+", body))
    if _core(body) in FILLERS or _core(body) in ("hmm", "mm", "hm"):
        body = body + body[-1] * extra          # "uhhhh", "ummm", "hmmmm"
    elif vowels:
        v = vowels[-1]
        if v.end() < len(body):
            extra = min(extra, 3)               # "uuup", not "uuuuuup": still reads as the word
        body = body[:v.end()] + v.group()[-1] * extra + body[v.end():]
    elif body:
        body = body + body[-1] * extra
    return lead + body + tail


def emphasize(word, style, strong=False):
    lead, body, tail = _parts(word)
    if style == "caps":
        body = body.upper()
    elif style == "markdown":
        body = f"**{body}**" if strong else f"*{body}*"
    return lead + body + tail


def deliberate_filler(cues, i):
    """A filler the speaker meant: quoted ('capture the uh') or clearly dragged out.
    Both Whisper's own timing and the voiced length must say it was held, since the voiced
    length can run on when the next word follows without a gap."""
    c = cues[i]
    if c["dur"] >= FILLER_HOLD_S and c.get("wdur", c["dur"]) >= 0.6:
        return True
    if i == 0:
        return False
    prev = cues[i - 1]
    return prev["core"] in QUOTERS and not re.search(r"[.,!?…;:]$", prev["text"].rstrip())


def _drop_filler(keep, cues, i):
    """Leave out filler cues[i]: fix up the punctuation of the word kept before it and
    the capital of the word after it. `keep` is the text kept so far (edited in place)."""
    c = cues[i]
    removed = c["text"].rstrip()
    ends_sentence = re.search(r"([.!?…]+)$", removed)
    if ends_sentence and keep:
        # Sentence-ending punctuation on the filler moves to the word before it
        # (unless that word already ends the sentence).
        prev = re.sub(r"[,;:]+$", "", keep[-1].rstrip())
        keep[-1] = prev if re.search(r"[.!?…]$", prev) else prev + ends_sentence.group(1)
    elif keep and keep[-1].rstrip().endswith(",") and _core(keep[-1]) in NO_COMMA_AFTER:
        keep[-1] = keep[-1].rstrip()[:-1]   # "the, um, emotion" -> "the emotion"
    if i + 1 < len(cues) and re.match(r"^\s*[A-Z]", c["text"]):
        # A filler that opened the sentence hands its capital to the next word.
        cues[i + 1]["text"] = re.sub(r"^(\s*)(\w)", lambda m: m.group(1) + m.group(2).upper(),
                                     cues[i + 1]["text"], count=1)


def _tidy(out):
    out = re.sub(r"\s+([.,!?…;:])", r"\1", out)       # no space before punctuation
    out = re.sub(r"([.!?…])\s+([a-z])", lambda m: m.group(1) + " " + m.group(2).upper(), out)
    out = re.sub(r"[ \t]{2,}", " ", out).strip()
    return out[:1].upper() + out[1:]


# A piece repeated 8+ times in a row ("Quar... Quar... Quar..." x14): Whisper got stuck.
# Real speech in past dictations repeats at most 6 times ("No, no, no, no, no, no"), so
# anything said on purpose is left alone.
_LOOP = re.compile(r"(\b\w[^\n]{0,60}?[\s.,!?…-]+)\1{7,}", re.IGNORECASE)


def looped(text):
    return bool(text and _LOOP.search(text))


def collapse_loops(text):
    """Keep one copy of a piece Whisper repeated 8+ times in a row."""
    return re.sub(r" {2,}", " ", _LOOP.sub(r"\1", text)).strip() if text else text


# Hesitation sounds that never belong in the text when clean-up is off.
HESITATIONS = {"um", "umm", "uh", "uhh", "uhm", "er", "erm"}


def drop_fillers(text):
    """Remove um/uh from plain text (clean-up "off"), fixing the commas and capitals
    around them: "So, um, it works. Uh, yes." -> "So, it works. Yes." Whisper is asked
    to write fillers down (that keeps its punctuation steady), so they go here."""
    tokens = re.findall(r"\s*\S+", text)
    cues = [{"text": t, "core": _core(t)} for t in tokens]
    if not any(c["core"] in HESITATIONS for c in cues):
        return text
    keep = []
    for i, c in enumerate(cues):
        if c["core"] in HESITATIONS:
            _drop_filler(keep, cues, i)
        else:
            keep.append(c["text"])
    out = "".join(keep)
    return _tidy(out) if out.strip() else ""


def rules_polish(cues, emphasis="markdown"):
    """Light clean-up without a language model."""
    cues = [dict(c) for c in cues]
    keep = []
    for i, c in enumerate(cues):
        if c["core"] in FILLERS and not deliberate_filler(cues, i):
            _drop_filler(keep, cues, i)
            continue
        text = c["text"]
        if is_stretched(cues, i):
            text = stretch_word(text, c["stretch"])
        if emphasis != "off" and (c.get("loud", 1.0) >= LOUD_STRONG and c["n"] >= 3
                                  and c["core"] not in FUNCTION_WORDS):
            text = emphasize(text, emphasis, strong=True)           # a raised voice
        elif emphasis != "off" and is_stressed(c, STRESS_LIGHT):
            text = emphasize(text, emphasis, strong=c["stress"] >= STRESS_LIGHT + 1.0)
        keep.append(text)
    return _tidy("".join(keep))


# --------------------------------------------------------------------------- Ollama ("smart")

SYSTEM_PROMPT = """You are the clean-up layer of a dictation app. You receive a verbatim transcript of what someone said. Some of how they said it is already written in: a stretched spelling (hellooo, uuup) is a word they dragged out, **bold** or CAPITALS is a word they shouted, and a word tagged word[stressed] is one they leaned on a little.
Write the text the speaker would have typed themselves:
- Fix punctuation, capitalization and sentence breaks. Keep their words, their order, their voice and their meaning. Never summarize, paraphrase, reorder or add anything. Every sentence of the input appears in the output.
- Reported speech gets quotation marks: she said, "What are you even doing here?" I responded, "I don't even know."
- Keep every stretched spelling, every **bold**, CAPITALS or *italics*, and every spelled-out word (H-E-L-L-O) exactly as written.
- Remove hesitation fillers (um, uh, er) and stutters or false starts. But a filler written in quotes ("uh") or dragged out (uhhhh) is one the speaker is quoting or exaggerating on purpose: keep it exactly as written, in its place. Keep interjections that carry a reaction (hmm, ugh, wow, oh).
- Remove "like" and "you know" only when they are pure verbal tics; keep them when they carry meaning or are clearly used for effect (e.g. "like, like, like"). A word the speaker says several times on purpose ("Test, test, test.", "no, no, no") stays repeated exactly that many times; only a stumble ("it, it doesn't") is collapsed.
{emphasis_rule}
- Remove every [stressed] tag. Output only the final text: no quotes around it, no notes, no headings."""

EMPHASIS_RULES = {
    "markdown": "- Mark emphasis the way people do in chat: *italics* for the word a sentence leans on. Examples of what to italicize: \"It's actually *really* bad\", \"Hmm, interesting. *Very* interesting.\", \"...based on all of this, *really*?\", \"I *told* you\". A [stressed] tag means the audio was louder there: italicize it if it is that kind of word, ignore it if it is a function word. Most words stay plain.",
    "caps": "- Mark emphasis the way people do in chat: CAPITALS for the word a sentence leans on. Examples: \"It's actually REALLY bad\", \"Hmm, interesting. VERY interesting.\", \"...based on all of this, REALLY?\". A [stressed] tag means the audio was louder there: capitalize it if it is that kind of word, ignore it if it is a function word. Most words stay plain. Never use asterisks.",
    "off": "- Do not add emphasis of your own (no italics, bold or capitals); just keep the words and any emphasis that is already written in.",
}


def ollama_models(url=DEFAULTS["ollama_url"], timeout=1.5):
    """Names of the models Ollama has, or None when it isn't running."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/tags", timeout=timeout) as r:
            data = json.load(r)
        return [m["name"] for m in data.get("models", [])]
    except Exception:
        return None


def pick_model(wanted, models):
    """The configured model if Ollama has it, else the first chat-capable one."""
    if not models:
        return None
    for m in models:
        if m == wanted or m.split(":")[0] == wanted.split(":")[0]:
            return m
    for m in models:
        if "embed" not in m.lower():
            return m
    return None


LLM_OPTIONS = {"temperature": 0.0, "seed": 7, "num_ctx": 8192}  # same text in, same text out


def warm(model, url=DEFAULTS["ollama_url"], timeout=180):
    """Load the model into memory now (and keep it there) so the first dictation isn't slow.
    Same options as the real call: Ollama reloads the model when the context size changes."""
    body = json.dumps({"model": model, "keep_alive": "30m", "options": LLM_OPTIONS}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        r.read()


def llm_polish(tagged, emphasis="markdown", model="gemma4", url=DEFAULTS["ollama_url"], timeout=90):
    """Ask the local model for the cleaned text. Raises on any failure or a bad answer.
    A small model now and then drops a whole sentence; when that happens it is asked once
    to put it back, which it does reliably."""
    system = SYSTEM_PROMPT.replace("{emphasis_rule}", EMPHASIS_RULES.get(emphasis, EMPHASIS_RULES["off"]))
    messages = [{"role": "system", "content": system}, {"role": "user", "content": tagged}]
    answer = _chat(messages, model, url, timeout)
    try:
        return check_answer(tagged, answer)
    except ValueError:
        lost = missing_sentences(tagged, answer)
        if not lost:
            raise
        messages += [{"role": "assistant", "content": answer},
                     {"role": "user", "content": "Your answer left out: " + " ".join(lost)
                      + " Reply with the complete text again, with that back in its place "
                        "and everything else unchanged."}]
        return check_answer(tagged, _chat(messages, model, url, timeout))


def _chat(messages, model, url, timeout):
    body = {"model": model, "stream": False, "think": False, "keep_alive": "30m",
            "options": LLM_OPTIONS, "messages": messages}
    req = urllib.request.Request(url.rstrip("/") + "/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["message"]["content"]


def missing_sentences(tagged, answer):
    """Sentences of the input whose words are nowhere in the answer (tics aside)."""
    plain = re.sub(r"\[(stressed|stretched[^\]]*|deliberate)\]", "", tagged)
    got = _content_words(answer)
    have = {tuple(got[i:i + k]) for k in (1, 2, 3) for i in range(len(got) - k + 1)}
    lost = []
    for sentence in re.split(r"(?<=[.!?…])\s+", plain.strip()):
        words = _content_words(sentence)
        if not words:
            continue
        probes = [tuple(words[i:i + 3]) for i in range(len(words) - 2)] or [tuple(words)]
        if not any(p in have for p in probes):
            lost.append(sentence.strip())
    return lost


def check_answer(tagged, answer):
    """The model must hand back roughly the same words, cleaned - not a summary or an essay."""
    out = answer.strip()
    if len(out) > 1 and out[0] == out[-1] == '"':
        out = out[1:-1].strip()
    out = re.sub(r"\[(stressed|stretched[^\]]*|deliberate)\]", "", out)  # a tag it forgot to remove
    if not out:
        raise ValueError("empty answer")
    plain = re.sub(r"\[(stressed|stretched[^\]]*|deliberate)\]", "", tagged)
    n_in, n_out = len(_words(plain)), len(_words(out))
    if n_in >= 8 and not 0.55 * n_in <= n_out <= 1.25 * n_in:
        raise ValueError(f"answer has {n_out} words for {n_in} spoken")
    # Nothing but tics may go missing: every run of three content words that was said
    # must still be there, in that order (a model sometimes drops a whole sentence).
    said, got = _content_words(plain), _content_words(out)
    runs = [tuple(said[i:i + 3]) for i in range(len(said) - 2)]
    if runs:
        have = {tuple(got[i:i + 3]) for i in range(len(got) - 2)}
        missing = sum(r not in have for r in runs)
        if missing >= 3 and missing > 0.08 * len(runs):
            raise ValueError(f"answer lost {missing} of {len(runs)} word runs")
    return out


def _words(text):
    return re.findall(r"[a-z0-9]+(?:'[a-z0-9]+)*", text.lower())   # don't, but 'tis -> tis


TICS = FILLERS | {"like", "you", "know", "i", "mean", "so", "yeah", "okay", "well", "right"}


def _content_words(text):
    words = [re.sub(r"(.)\1+", r"\1", w) for w in _words(text) if w not in TICS]  # "loreee" ~ "loree"
    return [w for i, w in enumerate(words) if i == 0 or w != words[i - 1]]  # "it, it" -> "it"


# --------------------------------------------------------------------------- entry point

def polish(audio, words, settings, log=lambda m: None):
    """Clean the transcript according to `settings` (the whisper settings dict).

    Returns (text, how) with how in off | light | smart. "smart" quietly becomes "light"
    when Ollama is missing, slow or answers nonsense; the raw transcript is never lost.
    """
    mode = settings.get("polish", "off")
    raw = "".join(t for t, _, _ in words).strip()
    if mode not in ("light", "smart") or not words:
        return drop_fillers(raw), "off"
    emphasis = settings.get("emphasis", "markdown")
    cues = word_cues(audio, words)
    if mode == "smart":
        url = settings.get("ollama_url") or DEFAULTS["ollama_url"]
        model = pick_model(settings.get("llm_model") or DEFAULTS["llm_model"], ollama_models(url))
        if model:
            t = time.time()
            try:
                text = llm_polish(tag_words(cues, emphasis), emphasis, model, url)
                log(f"smart clean-up by {model} in {time.time() - t:.1f}s")
                return text, "smart"
            except Exception as e:
                log(f"smart clean-up failed after {time.time() - t:.1f}s, using light rules: {e}")
        else:
            log("Ollama not running or no model installed, using light rules")
    return rules_polish(cues, emphasis), "light"
