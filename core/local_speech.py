"""Recognize short Mandarin commands with the installed Windows recognizer."""

import base64
import subprocess
import tempfile
from pathlib import Path


SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$culture = [Globalization.CultureInfo]::GetCultureInfo('zh-CN')
$engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine($culture)
try {
    $path = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine()))
    $directions = '前进','往前走','后退','往后走','左转','向左转','右转','向右转'
    $phrases = @('起身','站起来','收纳','停下','停止','急停') + $directions
    foreach ($direction in $directions) {
        foreach ($duration in @('半秒','一秒','两秒','二秒','三秒')) {
            $phrases += "$direction$duration"
        }
    }
    $builder = New-Object System.Speech.Recognition.GrammarBuilder
    $builder.Culture = $culture
    $choices = New-Object System.Speech.Recognition.Choices
    $choices.Add([string[]]$phrases)
    $builder.Append($choices)
    $engine.LoadGrammar((New-Object System.Speech.Recognition.Grammar($builder)))
    $engine.SetInputToWaveFile($path)
    $result = $engine.Recognize()
    if ($result -and $result.Confidence -ge 0.60) {
        [Console]::Write([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($result.Text)))
    }
} finally { $engine.Dispose() }
"""


def transcribe(recording):
    with tempfile.TemporaryDirectory(prefix="beni-speech-") as folder:
        wave = Path(folder) / "command.wav"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-protocol_whitelist", "pipe", "-i", "pipe:0",
             "-t", "5", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wave)],
            input=recording, capture_output=True, check=True, timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        script = base64.b64encode(SCRIPT.encode("utf-16-le")).decode("ascii")
        path = base64.b64encode(str(wave).encode("utf-8")) + b"\n"
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", script],
            input=path, capture_output=True, check=True, timeout=12,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    return base64.b64decode(result.stdout.strip()).decode("utf-8")
