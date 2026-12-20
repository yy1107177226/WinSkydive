"""Install verified speech assets and build the optional Windows control reader."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent
URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
       "sherpa-onnx-x-asr-160ms-streaming-zipformer-transducer-zh-en-int8-2026-06-05.tar.bz2")
DIGEST = "bdf2c0f2474d34bf479871b0f298c74a6f6bf15f24a492dc5401aa3041811915"
FILES = {"encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "tokens.txt"}


def unpack(archive, dest):
    with open(archive, "rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != DIGEST:
            raise ValueError("Invalid speech archive checksum")
    with tarfile.open(archive, "r:bz2") as tar:
        members = {Path(m.name).name: m for m in tar if m.isfile() and Path(m.name).name in FILES}
        if members.keys() != FILES:
            raise ValueError("Incomplete speech archive")
        for name, member in members.items():
            with tar.extractfile(member) as src, (dest / name).open("wb") as out:
                shutil.copyfileobj(src, out)


def speech():
    folder = ROOT / "asr"
    if all((folder / n).is_file() for n in FILES):
        return
    print("Downloading X-ASR from GitHub...")
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        archive = Path(tmp) / "model.tar.bz2"
        with urllib.request.urlopen(URL, timeout=90) as src, archive.open("wb") as out:
            shutil.copyfileobj(src, out)
        unpack(archive, Path(tmp))
        for name in FILES:
            (Path(tmp) / name).replace(folder / name)


def compile_reader():
    framework = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319"
    exe = ROOT / ".venv/controls.exe"
    src = ROOT / "skydive/Controls.cs"
    if exe.exists() and exe.stat().st_mtime >= src.stat().st_mtime:
        return
    exe.parent.mkdir(exist_ok=True)
    subprocess.run([framework / "csc.exe", "/nologo", "/optimize+", "/out:" + str(exe),
                    *["/r:" + str(framework / "WPF" / (name + ".dll"))
                      for name in ("UIAutomationClient", "UIAutomationTypes", "WindowsBase")],
                    src], check=True)


if __name__ == "__main__":
    try:
        compile_reader()
    except (OSError, subprocess.CalledProcessError):
        print("UI Automation unavailable. Screenshot mode remains available.")
    try:
        speech()
    except Exception as exc:
        print("Voice unavailable; retry on next launch:", type(exc).__name__)
