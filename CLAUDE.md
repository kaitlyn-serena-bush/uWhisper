# uWhisper

Windows dictation app (tray + hotkey) plus a backend tool that transcribes audio/video files.
Run tests with `.venv\Scripts\python -m pytest tests` (add `-m "not slow"` for the quick ones).

# Transcribing files (any agent)

To transcribe anything (one file, a list of files, or a folder; any audio or video format):

- MCP tool `transcribe` (server `uwhisper`) if it's loaded: `paths` (string or list), optional
  `output`, `redo`, `recursive`, `dry_run`, `polish` (off/light/smart), `language`.
- Otherwise the command line:
  ```
  "C:\Users\kbush\Documents\My Code\uWhisper\transcribe.cmd" "C:\path\to\file-or-folder" [more paths] [-o OUTPUT_FOLDER] [--redo] [--dry-run]
  ```
  `--list paths.txt` reads one path per line. The JSON summary goes to stdout, progress to stderr.
  Run big folders in the background; it's about 1-3% of the audio length on the GPU.
- Or the local API: `transcribe.cmd serve` then `POST http://127.0.0.1:8765/transcribe`
  with `{"paths": [...], "output": "...", "redo": false}`.

What it does: ffmpeg pulls the audio into a temp WAV (deleted afterwards), uWhisper's engine
transcribes it with the app's settings from `~\.uwhisper\config.json` (large-v3-turbo on the
RTX 5090), repeated-sentence loops are collapsed, and the app's Clean-up runs if it's on.

- Output default: `C:\Users\kbush\Documents` itself, no subfolder (local Documents, never OneDrive).
  Pass `-o` / `output` for anywhere else (e.g. `C:\Users\kbush\Documents\Captain's Logs\text\2024`).
- Names: `YYYY-MM-DDTHHMMSS-NN.txt` when the date is known (from the file name, else the
  file's creation-time metadata in UTC, like renamer.py), otherwise `<source name>.txt`.
  Videos with no sound get `[no audio]`, silence gets `[no speech]`.
- Files that already have a transcript in the output folder are skipped unless `redo`.
  `.uwhisper-transcripts.json` in the output folder records which source made which file.
- Code: `uwhisper_transcribe.py` (logic), `transcribe.py` (CLI + API), `uwhisper_mcp.py`
  (MCP server, no extra packages), tests in `tests/test_transcribe.py`.
- The old `My Code\Transcriber` scripts (toAudio.py, toText.py, transcribe_*.py) are retired
  (archived in `My Code\_archive\transcriber`); use this instead.

# Starting the app (2026-11-12)

Smart App Control blocks the installed, unsigned `%LOCALAPPDATA%\Programs\uWhisper\uWhisper.exe`. The Start Menu shortcut, `uWhisper.lnk` here and the HKCU Run entry run `.venv\Scripts\pythonw.exe uWhisper.pyw` instead (signed Python). From a Claude session start it via WMI (Win32_Process Create) so it isn't tied to Claude Desktop, and check `~\.uwhisper\uwhisper.log` for the hotkey and `model ... ready`. Never turn off Smart App Control.

The real "Start with Windows" entry still pointed at the installed exe (an October build) until 2026-12-14: a Claude session reads and writes its own private copy of HKCU and the Start Menu, so the 2026-11-12 change never reached Windows. To set or check it for real, run `set_autostart.ps1` in the Terminal panel (`run_in_terminal`), not through the PowerShell tool.

# Microphones (2026-12-14)

sounddevice reads the device list once. `App._device_tick` asks Windows every 2 seconds (`uwhisper_devices.signature()`, about 2 ms) and restarts PortAudio only when a mic was added, removed or made the Windows default, never while recording. It logs `microphones changed; Windows default is now ...`.

# Microphone clean-up hurts Whisper (2026-12-18)

Windows "Audio enhancements: Voice Clarity" (with Voice Focus) was on for the Logi C920e mic from 2026-12-14. It mutes the signal to exact digital zero between and around words (13-42% of a recording), which clipped word edges and blanked two quiet recordings. Turned Off on 2026-12-18; keep it off for every mic uWhisper uses. Check: a recording's share of samples with |x| < 1e-6 should be well under 1%.

Adding our own clean-up before Whisper was tested the same day on 16 real recordings, both large-v3-turbo and large-v3: ffmpeg noise reduction (afftdn), voice EQ/compression, loudness normalising, speechnorm and noisereduce each fixed some words and broke about as many (net gain within noise), and RNNoise deleted 50-80% of the speech on webcam audio. Don't add a denoiser in front of Whisper without a hand-checked reference transcript proving it helps.

Turning enhancements off changed the C920e's shared-mode rate from 48000 to 16000 Hz; uWhisper caches `default_samplerate`, so it had to be restarted to record again.

# When the graphics driver resets (2026-12-16)

An NVIDIA driver crash/reset (System event log, `nvlddmkm` id 153 "Reset TDR") leaves every running process with a dead CUDA connection: each transcription then fails with `CUDA failed with error ...` until the process restarts. `Engine.transcribe` notices this, logs `lost the GPU`, and sends that recording and all later ones to a helper process (`uwhisper_engine.py --worker`, class `Worker`). Don't reload the model on CUDA in the same process; it can hang or crash. The packaged exe has no helper and asks for a restart instead.
