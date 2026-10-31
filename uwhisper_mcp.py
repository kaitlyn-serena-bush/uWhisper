"""MCP server (stdio) that lets any Claude transcribe audio/video files with uWhisper.

Register once (Claude Code, all projects):
  claude mcp add --scope user uwhisper -- "C:\\Users\\kbush\\Documents\\My Code\\uWhisper\\.venv\\Scripts\\python.exe" "C:\\Users\\kbush\\Documents\\My Code\\uWhisper\\uwhisper_mcp.py"

Tool: transcribe(paths, output?, redo?, recursive?, dry_run?, polish?, language?)
The speech model is loaded on the first call and kept for later calls.
No extra packages: a small JSON-RPC loop over stdin/stdout.
"""
import json
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PROTOCOL = "2025-06-18"
VERSION = "1.0.0"

TOOL = {
    "name": "transcribe",
    "title": "Transcribe audio/video (uWhisper)",
    "description": (
        "Transcribe speech in audio or video files on this PC with uWhisper's local Whisper "
        "model (GPU). Give one file, a list of files, or a folder (searched recursively; any "
        "audio/video format ffmpeg reads). Transcripts are saved as .txt files named "
        "YYYY-MM-DDTHHMMSS-NN.txt when the recording date is known (file name or metadata), "
        "otherwise after the source file. Default output folder: C:\\Users\\kbush\\Documents\\"
        "Transcripts. Files that already have a transcript are skipped unless redo is true. "
        "Returns a JSON summary listing each file's status (transcribed, skipped, no_audio, "
        "no_speech, failed, would_transcribe) and output path. Use dry_run first for big "
        "folders: transcription takes roughly 1-3% of the audio length on the GPU."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "paths": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                      "description": "File or folder path, or a list of them (absolute Windows paths)."},
            "output": {"type": "string", "description": "Output folder. Default C:\\Users\\kbush\\Documents\\Transcripts."},
            "redo": {"type": "boolean", "description": "Transcribe again even if a transcript exists. Default false."},
            "recursive": {"type": "boolean", "description": "Search subfolders. Default true."},
            "dry_run": {"type": "boolean", "description": "Only list what would be transcribed and the names. Default false."},
            "polish": {"type": "string", "enum": ["off", "light", "smart"],
                       "description": "uWhisper clean-up level. Default: the app's setting."},
            "language": {"type": "string", "description": "Spoken language code like 'en'. Default: the app's setting."},
        },
        "required": ["paths"],
    },
}


class Server:
    def __init__(self, out, service=None):
        self.out = out
        self.write_lock = threading.Lock()
        self._service = service

    @property
    def service(self):
        if self._service is None:
            import transcribe
            self._service = transcribe.Service()
        return self._service

    def send(self, msg):
        data = (json.dumps(msg) + "\n").encode("utf-8")
        with self.write_lock:
            self.out.write(data)
            self.out.flush()

    def reply(self, mid, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": mid}
        if error:
            msg["error"] = error
        else:
            msg["result"] = result
        self.send(msg)

    def handle(self, msg):
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            self.reply(mid, {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                             "capabilities": {"tools": {}},
                             "serverInfo": {"name": "uwhisper", "version": VERSION},
                             "instructions": "Use the transcribe tool to turn speech in any local "
                                             "audio or video file (or a whole folder) into text."})
        elif method == "ping":
            self.reply(mid, {})
        elif method == "tools/list":
            self.reply(mid, {"tools": [TOOL]})
        elif method == "tools/call":
            # Off the reading thread, so pings still get answered during a long job.
            threading.Thread(target=self.call, args=(mid, params), daemon=True).start()
        elif mid is not None and method not in (None,) and not method.startswith("notifications/"):
            self.reply(mid, error={"code": -32601, "message": f"unknown method {method}"})

    def call(self, mid, params):
        if params.get("name") != "transcribe":
            self.reply(mid, error={"code": -32602, "message": f"unknown tool {params.get('name')}"})
            return
        args = dict(params.get("arguments") or {})
        token = (params.get("_meta") or {}).get("progressToken")
        try:
            if token is not None:
                def progress(i, n, src):
                    self.send({"jsonrpc": "2.0", "method": "notifications/progress",
                               "params": {"progressToken": token, "progress": i - 1, "total": n,
                                          "message": os.path.basename(src)}})
            else:
                progress = None
            summary = self.service.transcribe(args, progress=progress)
            self.reply(mid, {"content": [{"type": "text", "text": json.dumps(summary, indent=1)}],
                             "structuredContent": summary, "isError": not summary.get("ok", False)})
        except Exception as e:
            self.reply(mid, {"content": [{"type": "text", "text": f"transcribe failed: {e}"}],
                             "isError": True})

    def serve(self, inp):
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None,
                           "error": {"code": -32700, "message": "parse error"}})
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                if isinstance(m, dict):
                    self.handle(m)


def main():
    # stdout carries the protocol only. Anything the speech libraries print (Python or C
    # level) is sent to stderr instead.
    proto = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr
    Server(proto).serve(sys.stdin)


if __name__ == "__main__":
    main()
