# Points "Start with Windows" and the Start Menu shortcut at the current code
# (.venv\Scripts\pythonw.exe uWhisper.pyw) instead of an installed uWhisper.exe build.
# Run it from a normal PowerShell window: a Claude session only sees its own private copy
# of the registry and the Start Menu, so changes made from there don't reach Windows.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonw = Join-Path $here ".venv\Scripts\pythonw.exe"
$script = Join-Path $here "uWhisper.pyw"
$run = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"

Set-ItemProperty -Path $run -Name uWhisper -Value "`"$pythonw`" `"$script`""
"Start with Windows -> " + (Get-ItemProperty -Path $run -Name uWhisper).uWhisper

$shell = New-Object -ComObject WScript.Shell
$link = Join-Path ([Environment]::GetFolderPath('Programs')) "uWhisper.lnk"
$s = $shell.CreateShortcut($link)
"Start Menu shortcut was -> " + $s.TargetPath + " " + $s.Arguments
$s.TargetPath = $pythonw
$s.Arguments = "`"$script`""
$s.WorkingDirectory = $here
$s.IconLocation = (Join-Path $here "uWhisper.ico") + ",0"
$s.Description = "uWhisper - press your shortcut to record and transcribe"
$s.Save()
"Start Menu shortcut now -> " + $s.TargetPath + " " + $s.Arguments
