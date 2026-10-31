"""Tests for file transcription (uwhisper_transcribe, transcribe.py CLI/API, uwhisper_mcp).

Most tests use a fake speech engine so they run in a second; ffmpeg makes the media.
The slow test runs the real base.en model on a video made from a TTS clip.
"""
import datetime
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request

import pytest

import uwhisper_transcribe as T

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures", "tts")
PY = sys.executable

needs_ffmpeg = pytest.mark.skipif(not T.ffmpeg_available(), reason="ffmpeg not installed")


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    """A few small media files: video with sound, video without, audio, not media."""
    if not T.ffmpeg_available():
        pytest.skip("ffmpeg not installed")
    d = tmp_path_factory.mktemp("media")
    (d / "sub").mkdir()
    ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=64x64:d=1", "-f", "lavfi", "-i",
           "sine=frequency=440:duration=1", "-shortest", "-c:v", "libx264", "-c:a", "aac",
           "-metadata", "creation_time=2021-07-04T18:30:05Z", str(d / "C0001.mp4"))
    ffmpeg("-f", "lavfi", "-i", "color=c=red:s=64x64:d=1", "-c:v", "libx264",
           str(d / "sub" / "silent_video.mp4"))
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=300:duration=1", str(d / "sub" / "20140325_190549.mp3"))
    (d / "notes.txt").write_text("not media", encoding="utf-8")
    return d


class FakeEngine:
    model_name, device, compute_type = "fake", "cpu", "int8"

    def __init__(self, text="Hello there."):
        self.text = text
        self.calls = []

    def transcribe(self, path, words=False, timestamps=False):
        assert os.path.isfile(path) and path.endswith(".wav")
        assert timestamps, "files should be transcribed with timed segments"
        self.calls.append(path)
        if words:
            import numpy as np
            ws = [(" " + w, i * 0.3, i * 0.3 + 0.25) for i, w in enumerate(self.text.split())]
            return self.text, ws, np.zeros(16000, dtype="float32")
        return self.text


def fake(text="Hello there.", **settings):
    s = dict(polish="off")
    s.update(settings)
    eng = FakeEngine(text)
    return T.Transcriber(settings=s, engine=eng), eng


# ---------------------------------------------------------------- dates and names
@pytest.mark.parametrize("stem,expected", [
    ("2024-01-24T084840-00", datetime.datetime(2024, 1, 24, 8, 48, 40)),
    ("2026-10-24_22-38-42", datetime.datetime(2026, 10, 24, 22, 38, 42)),
    ("20140325_190549", datetime.datetime(2014, 3, 25, 19, 5, 49)),
    ("PXL_20230105_101112345", datetime.datetime(2023, 1, 5, 10, 11, 12)),
    ("VID_20190704-201500", datetime.datetime(2019, 7, 4, 20, 15, 0)),
    ("20140325190549", datetime.datetime(2014, 3, 25, 19, 5, 49)),
    ("C0001", None),
    ("GP015119", None),
    ("20141399_999999", None),       # not a real date
    ("my talk 2024", None),
])
def test_date_from_name(stem, expected):
    assert T.date_from_name(stem) == expected


def test_parse_creation_time():
    assert T.parse_creation_time("2021-07-04T18:30:05.000000Z") == datetime.datetime(2021, 7, 4, 18, 30, 5)
    assert T.parse_creation_time("2021-07-04T20:30:05+02:00") == datetime.datetime(2021, 7, 4, 18, 30, 5)
    assert T.parse_creation_time("2021-07-04 18:30:05.123456789Z") == datetime.datetime(2021, 7, 4, 18, 30, 5, 123456)
    assert T.parse_creation_time("1904-01-01T00:00:00Z") is None   # QuickTime "no date"
    assert T.parse_creation_time("1970-01-01T00:00:00Z") is None
    assert T.parse_creation_time("garbage") is None
    assert T.parse_creation_time(None) is None


def no_probe(_path):
    return {"created": None}


def test_plan_names_and_counters(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    files = [r"C:\a\20140325_190549.mp4", r"C:\b\20140325_190549.mov",
             r"C:\c\2024-01-24T084840-03.mp4", r"C:\d\C0001.mp4", r"C:\e\C0001.mp4",
             r"C:\f\bad:name?.wav"]
    jobs = T.plan(files, str(out), probe_fn=no_probe)
    names = [j["name"] for j in jobs]
    assert names == ["2014-03-25T190549-00", "2014-03-25T190549-01", "2024-01-24T084840-03",
                     "C0001", "C0001_2", "bad_name_"]
    assert [j["date_from"] for j in jobs][:3] == ["name", "name", "name"]
    assert jobs[3]["date"] is None and not any(j["exists"] for j in jobs)


def test_plan_uses_metadata_date(tmp_path):
    created = datetime.datetime(2021, 7, 4, 18, 30, 5)
    jobs = T.plan([r"C:\x\C0001.mp4"], str(tmp_path), probe_fn=lambda p: {"created": created})
    assert jobs[0]["name"] == "2021-07-04T183005-00"
    assert jobs[0]["date_from"] == "metadata"


def test_plan_respects_index_owners(tmp_path):
    """A name the index gives to another source is not reused; this source's own name is kept."""
    idx = T.Index(str(tmp_path))
    idx.record("2014-03-25T190549-00", r"C:\other\20140325_190549.mp4")
    idx.record("2014-03-25T190549-01", r"C:\mine\20140325_190549.mp4")
    (tmp_path / "2014-03-25T190549-01.txt").write_text("old", encoding="utf-8")
    jobs = T.plan([r"C:\new\20140325_190549.mp4", r"C:\mine\20140325_190549.mp4"],
                  str(tmp_path), idx, probe_fn=no_probe)
    assert jobs[0]["name"] == "2014-03-25T190549-02"
    assert jobs[1]["name"] == "2014-03-25T190549-01" and jobs[1]["exists"]


def test_plan_treats_unindexed_existing_transcript_as_done(tmp_path):
    """Transcripts from before the index (like Captain's Logs) are not made twice."""
    (tmp_path / "2014-03-25T190549-00.txt").write_text("old", encoding="utf-8")
    jobs = T.plan([r"C:\a\20140325_190549.mp4"], str(tmp_path), probe_fn=no_probe)
    assert jobs[0]["name"] == "2014-03-25T190549-00" and jobs[0]["exists"]


def test_find_inputs(media):
    files, problems = T.find_inputs([str(media), str(media / "nope.mp4")])
    names = [os.path.basename(f) for f in files]
    assert names == ["C0001.mp4", "20140325_190549.mp3", "silent_video.mp4"]
    assert problems == [(str(media / "nope.mp4"), "not found")]
    flat, _ = T.find_inputs(str(media), recursive=False)
    assert [os.path.basename(f) for f in flat] == ["C0001.mp4"]
    # a file named directly is always taken, and duplicates are dropped
    files, _ = T.find_inputs([str(media / "notes.txt"), str(media / "C0001.mp4"), str(media)])
    assert [os.path.basename(f) for f in files][:2] == ["notes.txt", "C0001.mp4"]
    assert len(files) == 4


def test_collapse_repetition():
    loop = "I went home. " + "Thank you. " * 8 + "Bye."
    assert T.collapse_repetition(loop) == "I went home. Thank you. Bye."
    assert T.collapse_repetition("Test, test, test.") == "Test, test, test."
    assert T.collapse_repetition("Yes. Yes.") == "Yes. Yes."   # two is not a loop
    assert T.collapse_repetition("a\na\na\nb") == "a\nb"
    assert T.collapse_repetition("") == ""


def test_load_settings_reads_app_config(tmp_path, monkeypatch):
    conf = tmp_path / "config.json"
    conf.write_text(json.dumps({"whisper": {"vad": True, "polish": "light", "junk": 1}}), encoding="utf-8")
    monkeypatch.setattr(T, "CONF_PATH", str(conf))
    s = T.load_settings({"language": "fr", "model": None})
    assert s["vad"] is True and s["polish"] == "light" and s["language"] == "fr"
    assert s["model"] == "large-v3-turbo" and "junk" not in s
    monkeypatch.setattr(T, "CONF_PATH", str(tmp_path / "missing.json"))
    assert T.load_settings()["polish"] == "off"


# ---------------------------------------------------------------- audio
@needs_ffmpeg
def test_probe_and_extract(media, tmp_path):
    p = T.probe(str(media / "C0001.mp4"))
    assert p["created"] == datetime.datetime(2021, 7, 4, 18, 30, 5)
    assert p["has_audio"] is True and 0.5 < p["duration"] < 2
    wav = tmp_path / "a.wav"
    assert T.extract_audio(str(media / "C0001.mp4"), str(wav)) is None
    import soundfile as sf
    info = sf.info(str(wav))
    assert info.samplerate == 16000 and info.channels == 2 and 0.5 < info.duration < 2
    assert T.extract_audio(str(media / "sub" / "silent_video.mp4"), str(tmp_path / "b.wav")) == T.NO_AUDIO
    with pytest.raises(RuntimeError, match="ffmpeg could not read"):
        T.extract_audio(str(media / "notes.txt"), str(tmp_path / "c.wav"))


# ---------------------------------------------------------------- whole runs
@needs_ffmpeg
def test_run_transcribes_skips_and_redoes(media, tmp_path, monkeypatch):
    temps = []
    real_mkdtemp = T.tempfile.mkdtemp
    monkeypatch.setattr(T.tempfile, "mkdtemp", lambda **k: temps.append(real_mkdtemp(**k)) or temps[-1])
    out = tmp_path / "out"
    tr, eng = fake("Thank you. Thank you. Thank you. Thank you.")
    s = tr.run([str(media)], out_dir=str(out))
    by = {os.path.basename(f["source"]): f for f in s["files"]}
    assert s["ok"] and s["counts"] == {"transcribed": 2, "no_audio": 1}
    assert os.path.basename(by["C0001.mp4"]["output"]) == "2021-07-04T183005-00.txt"
    assert by["C0001.mp4"]["date_from"] == "metadata"
    assert os.path.basename(by["20140325_190549.mp3"]["output"]) == "2014-03-25T190549-00.txt"
    assert os.path.basename(by["silent_video.mp4"]["output"]) == "silent_video.txt"
    assert (out / "2021-07-04T183005-00.txt").read_text(encoding="utf-8") == "Thank you.\n"
    assert (out / "silent_video.txt").read_text(encoding="utf-8") == T.NO_AUDIO + "\n"
    assert len(eng.calls) == 2
    assert temps and not any(os.path.exists(t) for t in temps)   # temp audio is gone
    idx = json.loads((out / T.INDEX_NAME).read_text(encoding="utf-8"))["transcripts"]
    assert idx["2021-07-04T183005-00"]["source"] == str(media / "C0001.mp4")

    s2 = tr.run([str(media)], out_dir=str(out))
    assert s2["counts"] == {"skipped": 3} and len(eng.calls) == 2

    eng.text = "Redone."
    s3 = tr.run([str(media / "C0001.mp4")], out_dir=str(out), redo=True)
    assert s3["counts"] == {"transcribed": 1}
    assert (out / "2021-07-04T183005-00.txt").read_text(encoding="utf-8") == "Redone.\n"
    assert s3["engine"]["model"] == "fake"


@needs_ffmpeg
def test_run_dry_run_writes_nothing(media, tmp_path):
    out = tmp_path / "out"
    tr, eng = fake()
    s = tr.run([str(media)], out_dir=str(out), dry_run=True)
    assert s["counts"] == {"would_transcribe": 3} and not eng.calls
    assert os.listdir(out) == []


@needs_ffmpeg
def test_run_reports_failures_and_no_speech(media, tmp_path):
    tr, _ = fake("")
    s = tr.run([str(media / "notes.txt"), str(media / "C0001.mp4"), str(tmp_path / "gone.wav")],
               out_dir=str(tmp_path / "o"))
    st = [f["status"] for f in s["files"]]
    assert sorted(st) == ["failed", "failed", "no_speech"] and not s["ok"]
    assert (tmp_path / "o" / "2021-07-04T183005-00.txt").read_text(encoding="utf-8") == T.NO_SPEECH + "\n"
    assert not (tmp_path / "o" / "notes.txt").exists()


@needs_ffmpeg
def test_run_with_light_cleanup_keeps_raw(media, tmp_path):
    tr, _ = fake("Um, I went, uh, home.", polish="light", emphasis="off")
    s = tr.run([str(media / "C0001.mp4")], out_dir=str(tmp_path))
    out = s["files"][0]["output"]
    text = open(out, encoding="utf-8").read()
    assert "uh" not in text.lower().split() and "home" in text
    assert open(out[:-4] + ".raw.txt", encoding="utf-8").read().strip() == "Um, I went, uh, home."


def test_no_ffmpeg_is_reported(tmp_path, monkeypatch):
    f = tmp_path / "a.wav"
    f.write_bytes(b"x")
    monkeypatch.setattr(T, "ffmpeg_available", lambda: False)
    tr, _ = fake()
    s = tr.run([str(f)], out_dir=str(tmp_path / "o"))
    assert s["files"][0]["status"] == "failed" and "ffmpeg" in s["files"][0]["error"]


# ---------------------------------------------------------------- command line
@needs_ffmpeg
def test_cli_dry_run_json(media, tmp_path):
    r = subprocess.run([PY, os.path.join(ROOT, "transcribe.py"), str(media / "C0001.mp4"),
                        str(media / "sub"), "-o", str(tmp_path), "--dry-run"],
                       capture_output=True, text=True, timeout=120, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    s = json.loads(r.stdout)
    assert s["counts"] == {"would_transcribe": 3} and s["output_dir"] == str(tmp_path)
    assert "[1/3]" in r.stderr


def test_cli_needs_paths():
    r = subprocess.run([PY, os.path.join(ROOT, "transcribe.py")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2


@needs_ffmpeg
def test_cli_list_file(media, tmp_path):
    lst = tmp_path / "list.txt"
    lst.write_text(f"# videos\n{media / 'C0001.mp4'}\n\n{media / 'sub' / '20140325_190549.mp3'}\n", encoding="utf-8")
    r = subprocess.run([PY, os.path.join(ROOT, "transcribe.py"), "--list", str(lst), "-o",
                        str(tmp_path / "o"), "--dry-run"], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["counts"] == {"would_transcribe": 2}


# ---------------------------------------------------------------- local API
@needs_ffmpeg
def test_http_api(media, tmp_path):
    import transcribe
    tr, eng = fake()
    server = transcribe.make_server(transcribe.Service(tr), port=0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port}"
        health = json.load(urllib.request.urlopen(base + "/health", timeout=10))
        assert health["ok"] and health["default_output"] == T.DEFAULT_OUT

        def post(body, headers=None):
            req = urllib.request.Request(base + "/transcribe", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **(headers or {})})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)

        code, s = post({"paths": str(media / "C0001.mp4"), "output": str(tmp_path)})
        assert code == 200 and s["counts"] == {"transcribed": 1} and len(eng.calls) == 1
        assert post({"paths": 5})[0] == 400
        assert post({"paths": "x"}, {"Origin": "https://evil.example"})[0] == 403
    finally:
        server.shutdown()


# ---------------------------------------------------------------- MCP
def mcp_session(*messages, timeout=60):
    p = subprocess.run([PY, os.path.join(ROOT, "uwhisper_mcp.py")],
                       input="".join(json.dumps(m) + "\n" for m in messages),
                       capture_output=True, text=True, timeout=timeout)
    return [json.loads(line) for line in p.stdout.splitlines() if line.strip()], p.stderr


def test_mcp_lists_tool():
    out, _ = mcp_session(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "nope"})
    by = {m["id"]: m for m in out}
    assert by[1]["result"]["serverInfo"]["name"] == "uwhisper"
    tool = by[2]["result"]["tools"][0]
    assert tool["name"] == "transcribe" and tool["inputSchema"]["required"] == ["paths"]
    assert by[3]["error"]["code"] == -32601


@needs_ffmpeg
def test_mcp_tool_call(media, tmp_path):
    """A real tools/call through the server object, with a fake engine."""
    import io
    import time
    import transcribe
    import uwhisper_mcp
    tr, eng = fake("From the tool.")
    buf = io.BytesIO()
    srv = uwhisper_mcp.Server(buf, service=transcribe.Service(tr))
    srv.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "transcribe", "_meta": {"progressToken": "p1"},
                           "arguments": {"paths": [str(media / "C0001.mp4")], "output": str(tmp_path)}}})
    for _ in range(200):
        msgs = [json.loads(x) for x in buf.getvalue().decode().splitlines()]
        if any(m.get("id") == 7 for m in msgs):
            break
        time.sleep(0.05)
    res = next(m for m in msgs if m.get("id") == 7)["result"]
    assert not res["isError"] and res["structuredContent"]["counts"] == {"transcribed": 1}
    assert any(m.get("method") == "notifications/progress" for m in msgs)
    out = res["structuredContent"]["files"][0]["output"]
    assert open(out, encoding="utf-8").read() == "From the tool.\n"


# ---------------------------------------------------------------- real model
@pytest.mark.slow
@needs_ffmpeg
def test_real_transcription_of_a_video(tmp_path):
    clip = os.path.join(FIXTURES, "fox.wav")
    if not os.path.exists(clip):
        pytest.skip("TTS fixtures not generated yet (run test_engine.py first)")
    video = tmp_path / "VID_20190704_201500.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=black:s=64x64:d=6", "-i", clip, "-shortest",
           "-c:v", "libx264", "-c:a", "aac", str(video))
    s = T.load_settings({"model": "base.en", "device": "cpu", "polish": "off", "language": "en"})
    tr = T.Transcriber(s)
    summary = tr.run([str(video)], out_dir=str(tmp_path / "out"))
    f = summary["files"][0]
    assert f["status"] == "transcribed", f
    assert os.path.basename(f["output"]) == "2019-07-04T201500-00.txt"
    text = open(f["output"], encoding="utf-8").read().lower()
    assert "quick brown fox" in text and "lazy dog" in text


def test_default_output_is_local_documents_itself():
    assert T.DEFAULT_OUT == os.path.join(os.path.expanduser("~"), "Documents")
    assert "onedrive" not in T.DEFAULT_OUT.lower()


@needs_ffmpeg
def test_run_without_output_uses_default(media, tmp_path, monkeypatch):
    monkeypatch.setattr(T, "DEFAULT_OUT", str(tmp_path / "Documents"))
    tr, _ = fake()
    s = tr.run([str(media / "C0001.mp4")])
    assert s["output_dir"] == str(tmp_path / "Documents")
    assert os.path.dirname(s["files"][0]["output"]) == str(tmp_path / "Documents")
