"""Tests for uwhisper_cleanup: acoustic cues on synthetic speech, the Light rules, and the
Smart (Ollama) path with the HTTP calls faked. No model and no network are needed."""
import json
import re
import time

import numpy as np
import pytest

import uwhisper_cleanup as cl

SR = cl.SR


# --------------------------------------------------------------------------- helpers

def _synth(spec):
    """Audio plus Whisper-style words from [(text, spoken_seconds, amplitude, hz, whisper_end)].
    Each word is a tone burst then 0.2 s of silence; whisper_end (optional) is where Whisper
    *claims* the word ended, to mimic its habit of cutting long words short."""
    audio, words, t = [], [], 0.0
    for item in spec:
        text, secs, amp, hz = item[:4]
        w_end = item[4] if len(item) > 4 else secs
        n = int(secs * SR)
        tt = np.arange(n) / SR
        audio.append((amp * np.sin(2 * np.pi * hz * tt)).astype(np.float32))
        words.append((text, t, t + w_end))
        audio.append(np.zeros(int(0.2 * SR), np.float32))
        t += secs + 0.2
    return np.concatenate(audio), words


NORMAL = [(" word%d" % i, 0.3, 0.1, 120) for i in range(14)]


def _cues(text, overrides=None):
    """Fake cue list straight from text (no audio): every word plain and unstressed;
    `overrides` = {word index: fields to change}."""
    out = []
    for i, tok in enumerate(re.findall(r"\s*\S+", text)):
        core = cl._core(tok)
        out.append(dict(text=tok, core=core, start=i * 0.5, end=i * 0.5 + 0.3, dur=0.3, wdur=0.3,
                        n=max(1, len(core)), rms=0.0, f0=0.0, stress=0.0, stretch=1.0, loud=1.0))
    for idx, fields in (overrides or {}).items():
        out[idx].update(fields)
    return out


# --------------------------------------------------------------------------- acoustic cues

def test_cues_keep_text_and_cover_every_word():
    audio, words = _synth(NORMAL)
    cues = cl.word_cues(audio, words)
    assert [c["text"] for c in cues] == [w for w, _, _ in words]
    assert all(0.25 <= c["dur"] <= 0.45 for c in cues)  # tone bursts, not the silence after
    assert all(abs(c["stretch"] - 1.0) < 0.3 for c in cues)


def test_stretched_word_found_even_when_whisper_cut_it_short():
    audio, words = _synth(NORMAL + [(" hello.", 2.0, 0.1, 120, 0.4)] + NORMAL)
    cues = cl.word_cues(audio, words)
    hello = cues[14]
    assert hello["dur"] > 1.8, hello            # end pushed forward along the voice
    assert cl.is_stretched(cues, 14)
    assert re.search(r"hello{3,}\.", cl.tag_words(cues))   # written in, not tagged
    assert re.search(r"hello{3,}\.", cl.rules_polish(cues))


def test_long_word_before_a_filler_is_hesitation_not_emphasis():
    audio, words = _synth(NORMAL + [(" improve", 1.6, 0.1, 120), (" the,", 0.3, 0.1, 120),
                                    (" uh,", 0.3, 0.1, 120)] + NORMAL)
    cues = cl.word_cues(audio, words)
    assert not cl.is_stretched(cues, 14)
    assert "improve the" in cl.tag_words(cues)


@pytest.mark.parametrize("word,held", [(" the", False), (" is", False), (" so", True), (" no,", True)])
def test_only_holdable_function_words_stretch(word, held):
    audio, words = _synth(NORMAL + [(word, 1.5, 0.1, 120)] + NORMAL)
    cues = cl.word_cues(audio, words)
    assert cl.is_stretched(cues, 14) is held


def test_loud_high_content_word_is_stressed_but_function_word_is_not():
    for word, expect in ((" really", True), (" the", False)):
        audio, words = _synth(NORMAL + [(word, 0.35, 0.4, 220)] + NORMAL)
        cues = cl.word_cues(audio, words)
        assert cues[14]["stress"] > cl.STRESS_STRONG, cues[14]
        assert cl.is_stressed(cues[14], cl.STRESS_SMART) is expect
        # a clearly shouted word is written in before the model sees it
        assert (f"**{word.strip()}**" in cl.tag_words(cues, "markdown")) is expect
        assert (word.strip().upper() in cl.tag_words(cues, "caps")) is expect
        assert "*" not in cl.tag_words(cues, "off") and "[" not in cl.tag_words(cues, "off")


def test_raised_voice_is_bold_and_a_bit_louder_is_a_hint():
    # Same pitch, no stretch: loudness alone decides. x2 = raised voice, x1.6 = stands out.
    audio, words = _synth(NORMAL + [(" shouting", 0.35, 0.2, 120), (" here,", 0.3, 0.1, 120),
                                    (" really", 0.35, 0.16, 120)] + NORMAL)
    cues = cl.word_cues(audio, words)
    assert cues[14]["loud"] > 1.9 and 1.5 <= cues[16]["loud"] < 2.0, (cues[14]["loud"], cues[16]["loud"])
    tagged = cl.tag_words(cues, "markdown")
    assert "**shouting**" in tagged and "really[stressed]" in tagged and "here," in tagged
    assert "**shouting**" in cl.rules_polish(cues, "markdown")       # Light marks a raised voice too
    assert "really" in cl.rules_polish(cues) and "*really*" not in cl.rules_polish(cues)
    assert "SHOUTING" in cl.tag_words(cues, "caps")


def test_guard_ignores_a_shortened_stretched_spelling():
    said = "Are many curious quaint in a forgotten loreee? While I ponder, nearly napping, there came a rapping."
    assert cl.check_answer(said, "Are many curious quaint in a forgotten loree? While I ponder, nearly napping, there came a rapping.")


def test_guard_ignores_an_added_apostrophe():
    said = "Tis some visitor at my chamber door, only this and nothing more, said the raven."
    assert cl.check_answer(said, "'Tis some visitor at my chamber door, only this and nothing more, said the raven.")


def test_prompt_asks_for_quotation_marks(monkeypatch):
    calls = _fake_ollama(monkeypatch, answer="ok")
    cl.llm_polish("she said hi.", "markdown", "gemma4:latest")
    assert "quotation marks" in calls[0][1]["messages"][0]["content"]


def test_mild_stress_is_only_a_hint_for_the_model():
    cues = _cues("It's actually really bad.", {2: dict(stress=cl.STRESS_SMART + 0.2)})
    assert cl.tag_words(cues) == "It's actually really[stressed] bad."
    cues = _cues("It's actually really bad.", {2: dict(stress=cl.STRESS_STRONG + 0.2)})
    assert cl.tag_words(cues) == "It's actually **really** bad."
    assert cl.tag_words(cues, "off") == "It's actually really bad."


def test_cues_on_empty_or_tiny_audio_do_not_crash():
    assert cl.word_cues(np.zeros(0, np.float32), []) == []
    cues = cl.word_cues(np.zeros(100, np.float32), [(" hi", 0.0, 0.1)])
    assert cues[0]["stress"] == 0.0 and cues[0]["stretch"] == 1.0


def test_cues_are_fast_on_a_long_recording():
    audio = (np.random.default_rng(0).standard_normal(SR * 600) * 0.05).astype(np.float32)
    words = [(" w%d" % i, i * 0.4, i * 0.4 + 0.3) for i in range(1500)]
    t = time.perf_counter()
    cl.word_cues(audio, words)
    assert time.perf_counter() - t < 8, "10 minutes of audio should take a few seconds at most"


# --------------------------------------------------------------------------- light rules

@pytest.mark.parametrize("said,typed", [
    ("Alright, um, it's time for an update.", "Alright, it's time for an update."),
    ("It misses a lot of the, um, emotion.", "It misses a lot of the emotion."),
    ("One, um, well, first off.", "One, well, first off."),
    ("Okay, um, so here we go.", "Okay, so here we go."),
    ("I'm not sure. Um... I want you to do it.", "I'm not sure. I want you to do it."),
    ("Um, but yeah, I feel like it works.", "But yeah, I feel like it works."),
    ("Uh, what am I thinking about? Uh, hmm.", "What am I thinking about? Hmm."),
    ("Better post-processing. Um... I want it.", "Better post-processing. I want it."),
    ("I want to capture the uh, because I'm exaggerating.", "I want to capture the uh, because I'm exaggerating."),
    ("I think the hmm is fine, but the uh... It would be nice.", "I think the hmm is fine, but the uh... It would be nice."),
    ("In those cases the uhs aren't necessary.", "In those cases the uhs aren't necessary."),
    ("So, um, uWhisper is okay.", "So, uWhisper is okay."),
    ("I want to, uh, do a deep dive.", "I want to do a deep dive."),
])
def test_light_drops_hesitation_fillers_but_keeps_deliberate_ones(said, typed):
    assert cl.rules_polish(_cues(said)) == typed


def test_tags_write_deliberate_fillers_the_way_people_type_them():
    cues = _cues("I want to capture the uh, because I'm, um, exaggerating.")
    assert cl.tag_words(cues) == 'I want to capture the "uh", because I\'m, um, exaggerating.'
    cues = _cues("Like, like, uh... Like, in that case.", {2: dict(dur=1.5, wdur=0.9)})
    assert cl.tag_words(cues) == "Like, like, uhhhh... Like, in that case."
    assert "[" not in cl.tag_words(_cues("Um, plain words, uh, here."))


def test_cue_end_never_runs_into_the_next_word():
    # "um" straight into "it's" with no gap: the voice continues, but it's the next word.
    audio, words = _synth(NORMAL + [(" um,", 0.3, 0.1, 120)] + NORMAL)
    audio2 = np.concatenate([audio[:int((14 * 0.5 + 0.3) * SR)],  # cut the silence after "um"
                             audio[int((14 * 0.5 + 0.5) * SR):]])
    words2 = words[:15] + [(t, s - 0.2, e - 0.2) for t, s, e in words[15:]]
    cues = cl.word_cues(audio2, words2)
    assert cues[14]["dur"] < 0.45, cues[14]
    assert not cl.deliberate_filler(cues, 14)


def test_light_keeps_a_dragged_out_filler_but_not_one_that_only_ran_on():
    cues = _cues("Like, like, uh... Like, in that case.", {2: dict(dur=1.2, wdur=0.9)})
    assert cl.rules_polish(cues) == "Like, like, uh... Like, in that case."
    # Voiced length long only because the next word followed without a gap: hesitation.
    cues = _cues("Like, like, uh... Like, in that case.", {2: dict(dur=1.2, wdur=0.3)})
    assert cl.rules_polish(cues) == "Like, like... Like, in that case."


def test_light_marks_only_very_strong_stress():
    cues = _cues("It's actually really bad.", {2: dict(stress=cl.STRESS_LIGHT + 0.1)})
    assert cl.rules_polish(cues, "markdown") == "It's actually *really* bad."
    assert cl.rules_polish(cues, "caps") == "It's actually REALLY bad."
    assert cl.rules_polish(cues, "off") == "It's actually really bad."
    cues[2]["stress"] = cl.STRESS_LIGHT + 1.5
    assert cl.rules_polish(cues, "markdown") == "It's actually **really** bad."
    cues[2]["stress"] = cl.STRESS_SMART  # a mere candidate is left alone in Light mode
    assert cl.rules_polish(cues, "markdown") == "It's actually really bad."


def test_light_never_marks_function_words_however_loud():
    cues = _cues("I don't always mind.", {0: dict(stress=5.0), 1: dict(stress=5.0)})
    assert cl.rules_polish(cues) == "I don't always mind."


def test_light_empty_input():
    assert cl.rules_polish([]) == ""
    assert cl.rules_polish(_cues("um, uh")) == ""


@pytest.mark.parametrize("word,ratio,out", [
    ("hello", 4, "helloooo"), (" hello.", 7, " helloooooo."), ("hmm", 3, "hmmmm"), ("so", 5, "sooooo"),
    ("No!", 3, "Nooo!"), ("Bad", 4, "Baaaad"), ("", 4, ""), ("hello", 2, "hellooo"), ("hello", 99, "helloooooo"),
])
def test_stretch_word(word, ratio, out):
    assert cl.stretch_word(word, ratio) == out


def test_emphasize_styles():
    assert cl.emphasize(" really,", "markdown") == " *really*,"
    assert cl.emphasize(" really,", "markdown", strong=True) == " **really**,"
    assert cl.emphasize(" really,", "caps") == " REALLY,"
    assert cl.emphasize(" really,", "off") == " really,"


# --------------------------------------------------------------------------- Ollama path

class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_ollama(monkeypatch, answer=None, models=("gemma4:latest",), fail=None, calls=None):
    """`answer` is the chat reply, or a list of replies given in turn."""
    calls = [] if calls is None else calls
    answers = list(answer) if isinstance(answer, list) else [answer]

    def urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        if fail:
            raise fail
        if url.endswith("/api/tags"):
            return FakeResponse({"models": [{"name": m} for m in models]})
        body = json.loads(req.data)
        calls.append((url, body))
        if url.endswith("/api/generate"):
            return FakeResponse({"done": True})
        reply = answers.pop(0) if len(answers) > 1 else answers[0]
        return FakeResponse({"message": {"role": "assistant", "content": reply}})

    monkeypatch.setattr(cl.urllib.request, "urlopen", urlopen)
    return calls


def test_ollama_models_when_not_running_is_none_and_quick():
    t = time.perf_counter()
    assert cl.ollama_models("http://127.0.0.1:1", timeout=0.5) is None
    assert time.perf_counter() - t < 3


def test_pick_model():
    assert cl.pick_model("gemma4", ["gemma4:latest"]) == "gemma4:latest"
    assert cl.pick_model("gemma4", ["gemma4:e2b", "gemma4:latest"]) == "gemma4:e2b"
    assert cl.pick_model("gemma4", ["nomic-embed-text", "llama3.2:3b"]) == "llama3.2:3b"
    assert cl.pick_model("gemma4", ["nomic-embed-text"]) is None
    assert cl.pick_model("gemma4", []) is None and cl.pick_model("gemma4", None) is None


def test_llm_polish_sends_tags_and_rules_and_returns_the_answer(monkeypatch):
    calls = _fake_ollama(monkeypatch, answer="It's actually *really* bad.")
    out = cl.llm_polish("It's actually really[stressed] bad.", "markdown", "gemma4:latest")
    assert out == "It's actually *really* bad."
    url, body = calls[0]
    assert url.endswith("/api/chat") and body["model"] == "gemma4:latest"
    assert body["think"] is False and body["options"]["temperature"] <= 0.2
    system = body["messages"][0]["content"]
    assert '("uh")' in system and "*italics*" in system and "exactly as written" in system
    assert body["messages"][1]["content"] == "It's actually really[stressed] bad."


def test_llm_polish_caps_rule(monkeypatch):
    calls = _fake_ollama(monkeypatch, answer="REALLY bad.")
    cl.llm_polish("really bad.", "caps", "gemma4:latest")
    assert "CAPITALS" in calls[0][1]["messages"][0]["content"]


@pytest.mark.parametrize("answer", [
    '"Quoted answer here."', "Answer with a leftover[stressed] tag.", "  padded  ",
])
def test_check_answer_tidies(answer):
    out = cl.check_answer("Some short input.", answer)
    assert "[" not in out and out == out.strip() and not out.startswith('"')


@pytest.mark.parametrize("answer", ["", "   ", "Too short.", "word " * 300])
def test_check_answer_rejects_empty_summary_or_essay(answer):
    tagged = " ".join(f"word{i}" for i in range(40))
    with pytest.raises(ValueError):
        cl.check_answer(tagged, answer)


def test_check_answer_rejects_a_dropped_sentence_but_allows_tics_and_stutters():
    said = ("Alright, we're trying this again. What is uuuup? **Heyyy**! So, um, based on all of this, "
            "really? Hmm, interesting. Very interesting. Okay. Uh, I'm curious to see how this turns out.")
    with pytest.raises(ValueError, match="lost"):
        cl.check_answer(said, "Alright, we're trying this again. **Heyyy**! So, based on all of this, "
                              "really? Hmm, interesting. Very interesting. Okay. I'm curious to see how this turns out.")
    kept = cl.check_answer(said, "Alright, we're trying this again. What is uuuup? **Heyyy**! So, based on all of "
                                 "this, *really*? Hmm, interesting. *Very* interesting. Okay. I'm curious to see how this turns out.")
    assert "*really*" in kept
    said = "It, it, like, doesn't capture, um, the emotion of what I'm, you know, saying, like, at all."
    assert cl.check_answer(said, "It doesn't capture the emotion of what I'm saying at all.")


SAID = ("Alright, we're trying this again. What is uuuup? **Heyyy**! So, um, based on all of this, "
        "really? Hmm, interesting. Very interesting. Okay. Uh, I'm curious to see how this turns out.")
DROPPED = ("Alright, we're trying this again. **Heyyy**! So, based on all of this, *really*? "
           "Hmm, interesting. *Very* interesting. Okay. I'm curious to see how this turns out.")
FULL = ("Alright, we're trying this again. What is uuuup? **Heyyy**! So, based on all of this, *really*? "
        "Hmm, interesting. *Very* interesting. Okay. I'm curious to see how this turns out.")


def test_missing_sentences():
    assert cl.missing_sentences(SAID, DROPPED) == ["What is uuuup?"]
    assert cl.missing_sentences(SAID, FULL) == []
    assert cl.missing_sentences("Um, okay. So, like, yeah.", "Okay.") == []  # only tics went


def test_llm_polish_asks_once_for_a_dropped_sentence(monkeypatch):
    calls = _fake_ollama(monkeypatch, answer=[DROPPED, FULL])
    assert cl.llm_polish(SAID, "markdown", "gemma4:latest") == FULL
    assert len(calls) == 2
    retry = calls[1][1]["messages"]
    assert retry[-2] == {"role": "assistant", "content": DROPPED}
    assert retry[-1]["role"] == "user" and "What is uuuup?" in retry[-1]["content"]


def test_llm_polish_gives_up_when_the_sentence_stays_lost(monkeypatch):
    _fake_ollama(monkeypatch, answer=[DROPPED, DROPPED])
    with pytest.raises(ValueError, match="lost"):
        cl.llm_polish(SAID, "markdown", "gemma4:latest")


def test_polish_off_returns_raw():
    audio, words = _synth(NORMAL)
    assert cl.polish(audio, words, {"polish": "off"}) == ("".join(w for w, _, _ in words).strip(), "off")
    assert cl.polish(audio, [], {"polish": "smart"}) == ("", "off")


def test_polish_smart_uses_the_model(monkeypatch):
    _fake_ollama(monkeypatch, answer="Cleaned by the model.")
    audio, words = _synth(NORMAL[:4])
    logs = []
    text, how = cl.polish(audio, words, {"polish": "smart", "emphasis": "markdown"}, log=logs.append)
    assert (text, how) == ("Cleaned by the model.", "smart")
    assert any("gemma4" in m for m in logs)


def test_polish_smart_falls_back_to_light_without_ollama(monkeypatch):
    _fake_ollama(monkeypatch, fail=ConnectionRefusedError())
    audio, words = _synth([(" Alright,", 0.3, 0.1, 120), (" um,", 0.3, 0.1, 120), (" go.", 0.3, 0.1, 120)])
    logs = []
    text, how = cl.polish(audio, words, {"polish": "smart"}, log=logs.append)
    assert (text, how) == ("Alright, go.", "light")
    assert any("Ollama" in m for m in logs)


def test_polish_smart_falls_back_to_light_on_a_bad_answer(monkeypatch):
    _fake_ollama(monkeypatch, answer="")
    audio, words = _synth([(" Alright,", 0.3, 0.1, 120), (" um,", 0.3, 0.1, 120), (" go.", 0.3, 0.1, 120)])
    logs = []
    text, how = cl.polish(audio, words, {"polish": "smart"}, log=logs.append)
    assert (text, how) == ("Alright, go.", "light")
    assert any("failed" in m for m in logs)


def test_warm_asks_ollama_to_keep_the_model_loaded(monkeypatch):
    calls = _fake_ollama(monkeypatch)
    cl.warm("gemma4:latest")
    assert calls[0][0].endswith("/api/generate") and calls[0][1]["keep_alive"]
    assert calls[0][1]["options"] == cl.LLM_OPTIONS  # a different context size would reload the model


def test_defaults_shape():
    assert cl.DEFAULTS["polish"] in cl.LEVELS and cl.DEFAULTS["emphasis"] in ("markdown", "caps", "off")
    assert cl.DEFAULTS["ollama_url"].startswith("http://localhost")


# --------------------------------------------------------------------------- clean-up off: no um/uh

@pytest.mark.parametrize("heard,typed", [
    ("That's, uh, not ideal.", "That's not ideal."),
    ("Uh, can you explain why?", "Can you explain why?"),
    ("When this is running, uh, in the background, um, I want it.", "When this is running, in the background, I want it."),
    ("It misses a lot of the, um, emotion.", "It misses a lot of the emotion."),
    ("I'm not sure. Um... I want you to do it.", "I'm not sure. I want you to do it."),
    ("It just goes off java.exe. Um, if we're doing tests.", "It just goes off java.exe. If we're doing tests."),
    ("Okay, so it works, uh.", "Okay, so it works."),
    ("We can track ums and stuff, umbrella, Uhura.", "We can track ums and stuff, umbrella, Uhura."),
    ("No fillers here.", "No fillers here."),
])
def test_drop_fillers_removes_um_and_uh_from_plain_text(heard, typed):
    assert cl.drop_fillers(heard) == typed


def test_drop_fillers_of_only_fillers_is_empty():
    assert cl.drop_fillers("Um, uh.") == ""


def test_polish_off_still_drops_fillers():
    words = [(" Alright,", 0, 0.3), (" um,", 0.3, 0.6), (" it", 0.6, 0.8), (" works.", 0.8, 1.0)]
    assert cl.polish(None, words, {"polish": "off"}) == ("Alright, it works.", "off")
