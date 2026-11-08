"""Transcribe audio and video files with uWhisper's speech engine (no UI).

Used three ways, all sharing this module:
  - command line:  transcribe.cmd <file | folder | list of files> [-o OUT] [--redo]
  - local API:     transcribe.cmd serve      (POST http://127.0.0.1:8765/transcribe)
  - MCP tool:      uwhisper_mcp.py           (tool "transcribe", for any Claude)

For each input file:
  1. ffmpeg pulls the audio into a temporary WAV (deleted right after).
  2. uWhisper's engine transcribes it: same model, GPU setup, style prompt and
     quiet-point chunking as dictation, using the settings in ~/.uwhisper/config.json.
  3. The same post-processing as dictation: repeated-sentence loops are collapsed and,
     if Clean-up is on in uWhisper, the Light/Smart clean-up runs (the raw text is kept
     next to it as .raw.txt).
  4. The transcript is saved as YYYY-MM-DDTHHMMSS-NN.txt when the recording date is known
     (from the file name, else the file's own creation-time metadata, in UTC like
     renamer.py), otherwise as <source name>.txt.

Files that already have a transcript are skipped unless redo=True. A small index file
(.uwhisper-transcripts.json) in the output folder remembers which source made which
transcript, so dated names stay stable between runs.
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

DEFAULT_OUT = os.path.join(os.path.expanduser("~"), "Documents")  # local, never OneDrive
INDEX_NAME = ".uwhisper-transcripts.json"
CONF_PATH = os.path.join(os.path.expanduser("~"), ".uwhisper", "config.json")
NO_AUDIO = "[no audio]"
NO_SPEECH = "[no speech]"
FFMPEG_TIMEOUT = 3600  # seconds; a damaged file must not hang a long batch

AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".oga", ".opus", ".wma",
              ".aif", ".aiff", ".amr", ".ac3", ".mka", ".caf", ".3ga", ".weba"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".wmv", ".flv", ".webm", ".mts",
              ".m2ts", ".ts", ".3gp", ".3g2", ".mpg", ".mpeg", ".vob", ".ogv", ".mxf",
              ".insv", ".lrv", ".dv"}
MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS

STAMP_FMT = "%Y-%m-%dT%H%M%S"
DATED_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{6})-(\d{2})$")
# Date patterns found in camera/phone/app file names, most specific first.
NAME_DATES = [
    re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})T(\d{2})(\d{2})(\d{2})(?!\d)"),          # 2024-01-24T084840
    re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})[ _](\d{2})[-.](\d{2})[-.](\d{2})(?!\d)"),  # 2026-10-24_22-38-42
    re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})"),                # 20140325_190549, PXL_..., VID_...
    re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?!\d)"),              # 20140325190549
]


# ---------------------------------------------------------------- finding files
def find_inputs(paths, recursive=True):
    """Media files to transcribe, in a stable order. A file named directly is always
    taken (any format ffmpeg reads); folders are searched for audio/video extensions.
    Returns (files, problems) where problems is [(path, reason)]."""
    if isinstance(paths, str):
        paths = [paths]
    files, problems, seen = [], [], set()

    def add(p):
        key = os.path.normcase(os.path.abspath(p))
        if key not in seen:
            seen.add(key)
            files.append(os.path.abspath(p))

    for p in paths:
        p = os.path.expandvars(os.path.expanduser(str(p).strip().strip('"')))
        if os.path.isfile(p):
            add(p)
        elif os.path.isdir(p):
            found = []
            if recursive:
                for root, dirs, names in os.walk(p):
                    dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                    found += [os.path.join(root, n) for n in names]
            else:
                found = [os.path.join(p, n) for n in os.listdir(p)
                         if os.path.isfile(os.path.join(p, n))]
            for f in sorted(found, key=lambda x: x.lower()):
                if os.path.splitext(f)[1].lower() in MEDIA_EXTS:
                    add(f)
        else:
            problems.append((p, "not found"))
    return files, problems


# ---------------------------------------------------------------- dates and names
def _valid(parts):
    try:
        dt = datetime.datetime(*map(int, parts))
    except ValueError:
        return None
    return dt if 1990 <= dt.year <= 2100 else None


def date_from_name(stem):
    """Recording time written in a file name, or None."""
    for pat in NAME_DATES:
        for m in pat.finditer(stem):
            dt = _valid(m.groups())
            if dt:
                return dt
    return None


def parse_creation_time(value):
    """An ffprobe creation_time ('2024-05-13T15:33:22.000000Z') as naive UTC, or None.
    Placeholder dates (before 2000, e.g. the 1904/1970 epochs) count as unknown."""
    if not value:
        return None
    v = value.strip().replace("Z", "+00:00")
    v = re.sub(r"(\.\d{6})\d+", r"\1", v)  # Python takes at most 6 fraction digits
    try:
        dt = datetime.datetime.fromisoformat(v.replace(" ", "T", 1))
    except ValueError:
        return None
    if dt.tzinfo:
        dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return dt if dt.year >= 2000 else None


def probe(path):
    """ffprobe facts about a file: {'created': datetime|None, 'duration': float|None,
    'has_audio': bool|None}. None values mean ffprobe could not tell."""
    out = {"created": None, "duration": None, "has_audio": None}
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json",
                            "-show_format", "-show_streams", path],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, creationflags=_NO_WINDOW)
        info = json.loads(r.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return out
    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    tags = [fmt.get("tags") or {}] + [s.get("tags") or {} for s in streams]
    for t in tags:
        low = {k.lower(): v for k, v in t.items()}
        dt = parse_creation_time(low.get("creation_time") or low.get("com.apple.quicktime.creationdate"))
        if dt:
            out["created"] = dt
            break
    try:
        out["duration"] = float(fmt["duration"])
    except (KeyError, TypeError, ValueError):
        pass
    if info:
        out["has_audio"] = any(s.get("codec_type") == "audio" for s in streams)
    return out


def recording_date(path, probed=None):
    """(datetime, how) where how is 'name' or 'metadata'; (None, None) when unknown."""
    stem = os.path.splitext(os.path.basename(path))[0]
    dt = date_from_name(stem)
    if dt:
        return dt, "name"
    probed = probed if probed is not None else probe(path)
    if probed.get("created"):
        return probed["created"], "metadata"
    return None, None


def _safe_stem(stem):
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" .")
    return stem or "recording"


class Index:
    """Which source file made which transcript, saved in the output folder."""

    def __init__(self, out_dir):
        self.path = os.path.join(out_dir, INDEX_NAME)
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self.names = data.get("transcripts", {}) if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.names = {}

    def owner(self, name):
        e = self.names.get(name)
        return e.get("source") if isinstance(e, dict) else None

    def name_for(self, source):
        key = os.path.normcase(source)
        for name, e in self.names.items():
            if isinstance(e, dict) and os.path.normcase(e.get("source", "")) == key:
                return name
        return None

    def record(self, name, source):
        self.names[name] = {"source": source,
                            "at": datetime.datetime.now().isoformat(timespec="seconds")}

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"transcripts": self.names}, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)


def plan(files, out_dir, index=None, probe_fn=None):
    """Decide each file's transcript name. Returns a list of dicts with
    source, name (without .txt), date, date_from, exists (a transcript is already there).

    Dated names: YYYY-MM-DDTHHMMSS-NN, where NN counts up from 00 for files from the same
    second (a source already named that way keeps its name). Undated: the source's own
    name, with _2, _3... if two different sources share it."""
    index = index or Index(out_dir)
    probe_fn = probe_fn or probe
    taken = {}  # name.lower() -> source, for this run
    out = []

    def owner(name):
        return taken.get(name.lower()) or index.owner(name)

    def exists(name):
        return os.path.exists(os.path.join(out_dir, name + ".txt"))

    def free(name, src):
        """True if `name` can belong to src: unused, or already src's."""
        o = owner(name)
        if o is not None:
            return os.path.normcase(o) == os.path.normcase(src)
        return True

    for src in files:
        stem = os.path.splitext(os.path.basename(src))[0]
        known = index.name_for(src)
        dt, how = date_from_name(stem), "name"
        if dt is None:
            dt, how = recording_date(src, probe_fn(src))
        if known and known.lower() not in taken:
            name = known
        elif DATED_NAME.match(stem) and free(stem, src):
            name = stem
        elif dt is not None:
            base = dt.strftime(STAMP_FMT)
            name = None
            for n in range(100):
                cand = f"{base}-{n:02d}"
                if not free(cand, src):
                    continue
                # A transcript made earlier without an index entry (e.g. by the old tool)
                # is taken to be this file's only for the first free number.
                name = cand
                break
            name = name or f"{base}-{_safe_stem(stem)}"
        else:
            base = _safe_stem(stem)
            name, n = base, 2
            while not free(name, src):
                name, n = f"{base}_{n}", n + 1
        taken[name.lower()] = src
        out.append({"source": src, "name": name, "date": dt.isoformat() if dt else None,
                    "date_from": how if dt else None, "exists": exists(name)})
    return out


# ---------------------------------------------------------------- audio
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def ffmpeg_available():
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def extract_audio(src, dst):
    """Write src's audio to dst as 16 kHz 16-bit WAV (up to 2 channels, so the engine can
    still pick the louder one). Returns None on success, NO_AUDIO when the file has no
    sound, or raises RuntimeError with ffmpeg's message."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", src,
           "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "2", "-ar", "16000",
           "-c:a", "pcm_s16le", dst]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=FFMPEG_TIMEOUT, creationflags=_NO_WINDOW)
    except FileNotFoundError:
        raise RuntimeError("ffmpeg is not installed (winget install Gyan.FFmpeg)")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ffmpeg took longer than {FFMPEG_TIMEOUT // 60} minutes")
    err = (r.stderr or "").strip()
    if r.returncode != 0:
        if "matches no streams" in err or "does not contain any stream" in err:
            return NO_AUDIO
        raise RuntimeError("ffmpeg could not read the audio: " + (err.splitlines() or ["?"])[-1])
    if not os.path.exists(dst) or os.path.getsize(dst) <= 44:  # WAV header only
        return NO_AUDIO
    return None


# ---------------------------------------------------------------- post-processing
def _norm(s):
    return re.sub(r"\s+", " ", s.strip().lower().strip(" .!?,;:'\""))


def collapse_repetition(text, min_run=3):
    """Whisper sometimes loops ("Thank you. Thank you. Thank you. ..."). Keep one copy of
    a sentence repeated `min_run`+ times in a row. (From the old Transcriber tool.)"""
    if not text:
        return text
    inline = re.compile(r"(\b[^.\n]{1,160}[.?!])\s*(?:\1\s*){%d,}" % (min_run - 1), re.IGNORECASE)
    text = inline.sub(r"\1 ", text).strip()
    lines, prev, run = [], None, 0
    for line in text.splitlines():
        n = _norm(line)
        if n and n == prev:
            run += 1
            continue
        prev, run = (n or None), 1
        lines.append(line)
    return re.sub(r" {2,}", " ", "\n".join(lines)).strip()


# ---------------------------------------------------------------- settings / engine
def load_settings(overrides=None):
    """uWhisper's speech + clean-up settings (from the app's config), plus overrides."""
    import uwhisper_cleanup as cleanup
    import uwhisper_engine as engine
    s = dict(engine.DEFAULTS)
    s.update(cleanup.DEFAULTS)
    try:
        with open(CONF_PATH, encoding="utf-8") as f:
            saved = (json.load(f) or {}).get("whisper") or {}
        if isinstance(saved, dict):
            s.update({k: v for k, v in saved.items() if k in s})
    except (OSError, ValueError, AttributeError):
        pass
    for k, v in (overrides or {}).items():
        if v is not None and k in s:
            s[k] = v
    return s


class Transcriber:
    """Keeps one loaded engine so a batch (or a long-running server) loads the model once."""

    def __init__(self, settings=None, engine=None, log=None):
        self.settings = settings if settings is not None else load_settings()
        self.log = log or (lambda m: None)
        self._engine = engine

    @property
    def engine(self):
        if self._engine is None:
            import uwhisper_engine
            e = uwhisper_engine.Engine(self.settings, log=self.log)
            t = time.time()
            e.load()
            self.log(f"speech model {e.model_name} loaded on {e.device} ({e.compute_type}) "
                     f"in {time.time() - t:.1f}s")
            self._engine = e
        return self._engine

    def _engine_transcribe(self, wav, words=False):
        # Timed segments: files are often conversations or background talk, where the
        # untimed batch mode drops most sentences (see Engine.transcribe).
        return self.engine.transcribe(wav, words=words, timestamps=True)

    def text_of(self, wav):
        """(text, raw) for a 16 kHz WAV, with uWhisper's post-processing."""
        s = self.settings
        if s.get("polish") in ("light", "smart"):
            import uwhisper_cleanup as cleanup
            raw, words, audio = self._engine_transcribe(wav, words=True)
            raw = collapse_repetition(raw)
            text, _how = cleanup.polish(audio, words, s, log=self.log)
            text = collapse_repetition(text) if text.strip() else raw
        else:
            import uwhisper_cleanup as cleanup
            heard = collapse_repetition(self._engine_transcribe(wav))
            raw = text = cleanup.drop_fillers(heard) or heard  # no um/uh, no .raw copy
        return text, raw

    def run(self, paths, out_dir=None, redo=False, recursive=True, dry_run=False,
            progress=None):
        """Transcribe everything in `paths`. Returns the machine-readable summary."""
        out_dir = os.path.abspath(os.path.expandvars(os.path.expanduser(out_dir or DEFAULT_OUT)))
        files, problems = find_inputs(paths, recursive=recursive)
        summary = {"output_dir": out_dir, "dry_run": bool(dry_run), "redo": bool(redo),
                   "files": [], "counts": {}}
        for p, why in problems:
            summary["files"].append({"source": p, "status": "failed", "error": why})
        if files and not ffmpeg_available():
            for f in files:
                summary["files"].append({"source": f, "status": "failed",
                                         "error": "ffmpeg is not installed (winget install Gyan.FFmpeg)"})
            files = []
        os.makedirs(out_dir, exist_ok=True)
        index = Index(out_dir)
        jobs = plan(files, out_dir, index)
        t_all = time.time()
        for i, job in enumerate(jobs, 1):
            out_txt = os.path.join(out_dir, job["name"] + ".txt")
            item = {"source": job["source"], "output": out_txt, "date": job["date"],
                    "date_from": job["date_from"]}
            if progress:
                progress(i, len(jobs), job["source"])
            if job["exists"] and not redo:
                item["status"] = "skipped"
                item["reason"] = "transcript already exists"
                if index.owner(job["name"]) is None:
                    index.record(job["name"], job["source"])
            elif dry_run:
                item["status"] = "would_transcribe"
            else:
                item.update(self._one(job["source"], out_txt))
                if item["status"] != "failed":
                    index.record(job["name"], job["source"])
            summary["files"].append(item)
            if not dry_run:
                try:
                    index.save()
                except OSError as e:
                    self.log(f"could not save {INDEX_NAME}: {e}")
        counts = {}
        for f in summary["files"]:
            counts[f["status"]] = counts.get(f["status"], 0) + 1
        summary["counts"] = counts
        summary["seconds"] = round(time.time() - t_all, 1)
        if self._engine is not None and getattr(self._engine, "model_name", None):
            summary["engine"] = {"model": self._engine.model_name,
                                 "device": self._engine.device,
                                 "compute_type": self._engine.compute_type}
        summary["ok"] = counts.get("failed", 0) == 0
        return summary

    def _one(self, src, out_txt):
        t = time.time()
        tmp = tempfile.mkdtemp(prefix="uwhisper-")
        try:
            wav = os.path.join(tmp, "audio.wav")
            if extract_audio(src, wav) == NO_AUDIO:
                text, raw, status = NO_AUDIO, NO_AUDIO, "no_audio"
                seconds = 0.0
            else:
                seconds = os.path.getsize(wav) / (16000 * 2 * 2)
                text, raw = self.text_of(wav)
                status = "transcribed" if text.strip() else "no_speech"
                text = text.strip() or NO_SPEECH
            _write(out_txt, text)
            raw_txt = out_txt[:-4] + ".raw.txt"
            if raw.strip() and raw.strip() != text.strip():
                _write(raw_txt, raw.strip())
            elif os.path.exists(raw_txt):
                os.remove(raw_txt)  # a redo without clean-up: drop the stale raw copy
            self.log(f"{status}: {src} -> {out_txt} ({time.time() - t:.1f}s)")
            return {"status": status, "chars": len(text) if status == "transcribed" else 0,
                    "audio_seconds": round(seconds, 1), "seconds": round(time.time() - t, 1)}
        except Exception as e:
            self.log(f"failed: {src}: {e}")
            return {"status": "failed", "error": str(e), "seconds": round(time.time() - t, 1)}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def _write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    os.replace(tmp, path)
