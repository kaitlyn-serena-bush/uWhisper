@echo off
rem Transcribe audio/video files with uWhisper. See transcribe.py for options.
"%~dp0.venv\Scripts\python.exe" "%~dp0transcribe.py" %*
