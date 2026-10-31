"""Command line and local API for transcribing audio/video files with uWhisper.

  transcribe.cmd FILE_OR_FOLDER [MORE ...] [-o OUTPUT_FOLDER] [--redo] [--no-recursive]
                 [--dry-run] [--polish off|light|smart] [--language en] [--model NAME]
  transcribe.cmd --list paths.txt          (one path per line)
  transcribe.cmd serve [--port 8765]       (local API, see below)

Progress goes to stderr; the summary is printed to stdout as JSON. Exit code 0 when
nothing failed, 1 when something did, 2 for bad arguments.

Local API (127.0.0.1 only):
  GET  /health                 -> {"ok": true, "engine": ...}
  POST /transcribe  JSON body  {"paths": [...], "output": "...", "redo": false,
                                "recursive": true, "dry_run": false}
                               -> the same summary as the command line
"""
import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import uwhisper_transcribe as T  # noqa: E402

DEFAULT_PORT = 8765


def _err(msg):
    print(msg, file=sys.stderr, flush=True)


def _overrides(ns_or_dict):
    get = ns_or_dict.get if isinstance(ns_or_dict, dict) else lambda k: getattr(ns_or_dict, k, None)
    return {"polish": get("polish"), "language": get("language"), "model": get("model"),
            "device": get("device")}


# ---------------------------------------------------------------- local API
class Service:
    """One Transcriber shared by all requests; one job at a time (one GPU)."""

    def __init__(self, transcriber=None):
        self.transcriber = transcriber or T.Transcriber(log=_err)
        self.lock = threading.Lock()

    def transcribe(self, body, progress=None):
        paths = body.get("paths") or body.get("path")
        if isinstance(paths, str):
            paths = [paths]
        if not paths or not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise ValueError('"paths" must be a file/folder path or a list of them')
        with self.lock:
            tr = self.transcriber
            over = {k: v for k, v in _overrides(body).items() if v is not None}
            changed = {k: v for k, v in over.items() if tr.settings.get(k) != v}
            if changed:
                tr.settings.update(changed)
                if any(k in ("model", "device") for k in changed):
                    tr._engine = None  # reload with the new model/device
            return tr.run(paths, out_dir=body.get("output"), redo=bool(body.get("redo")),
                          recursive=body.get("recursive", True) is not False,
                          dry_run=bool(body.get("dry_run")), progress=progress)

    def health(self):
        e = self.transcriber._engine
        return {"ok": True, "busy": self.lock.locked(),
                "engine": {"model": e.model_name, "device": e.device} if e is not None and
                getattr(e, "model_name", None) else None,
                "default_output": T.DEFAULT_OUT}


def make_server(service, port=DEFAULT_PORT, host="127.0.0.1"):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, obj):
            data = json.dumps(obj, indent=1).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.rstrip("/") in ("", "/health"):
                self._send(200, service.health())
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path.rstrip("/") != "/transcribe":
                self._send(404, {"error": "not found"})
                return
            # Browsers can reach localhost; only accept plain JSON from local tools.
            if self.headers.get("Origin"):
                self._send(403, {"error": "browser requests are not allowed"})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
                self._send(200, service.transcribe(body))
            except ValueError as e:
                self._send(400, {"error": str(e)})
            except Exception as e:  # keep the server up
                self._send(500, {"error": str(e)})

        def log_message(self, fmt, *args):
            _err("api: " + fmt % args)

    return ThreadingHTTPServer((host, port), Handler)


# ---------------------------------------------------------------- command line
def build_parser():
    p = argparse.ArgumentParser(prog="transcribe", description=__doc__.split("\n\n")[0])
    p.add_argument("paths", nargs="*", help="audio/video files and/or folders")
    p.add_argument("-o", "--output", help=f"output folder (default {T.DEFAULT_OUT})")
    p.add_argument("--list", help="a text file with one path per line")
    p.add_argument("--redo", action="store_true", help="transcribe again even if a transcript exists")
    p.add_argument("--no-recursive", action="store_true", help="don't look inside subfolders")
    p.add_argument("--dry-run", action="store_true", help="only show what would be done")
    p.add_argument("--polish", choices=["off", "light", "smart"], help="clean-up level (default: uWhisper's setting)")
    p.add_argument("--language", help="spoken language code, e.g. en (default: uWhisper's setting)")
    p.add_argument("--model", help="Whisper model (default: uWhisper's setting)")
    p.add_argument("--device", choices=["auto", "cuda", "cpu"])
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["serve"]:
        sp = argparse.ArgumentParser(prog="transcribe serve")
        sp.add_argument("--port", type=int, default=DEFAULT_PORT)
        a = sp.parse_args(argv[1:])
        server = make_server(Service(), a.port)
        _err(f"uWhisper transcribe API on http://127.0.0.1:{a.port} (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0

    args = build_parser().parse_args(argv)
    paths = list(args.paths)
    if args.list:
        try:
            with open(args.list, encoding="utf-8-sig") as f:
                paths += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        except OSError as e:
            _err(f"can't read --list file: {e}")
            return 2
    if not paths:
        build_parser().print_usage(sys.stderr)
        _err("give at least one file or folder")
        return 2

    settings = T.load_settings(_overrides(args))
    tr = T.Transcriber(settings, log=_err)
    summary = tr.run(paths, out_dir=args.output, redo=args.redo,
                     recursive=not args.no_recursive, dry_run=args.dry_run,
                     progress=lambda i, n, src: _err(f"[{i}/{n}] {src}"))
    print(json.dumps(summary, indent=1))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
