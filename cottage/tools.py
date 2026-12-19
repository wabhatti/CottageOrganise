"""Locate bundled external tools and wrap ExifTool in a persistent (-stay_open) process."""
from __future__ import annotations

import json
import os
import subprocess
import threading

from .config import PROJECT_ROOT

TOOLS_DIR = PROJECT_ROOT / "tools"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class ToolMissingError(RuntimeError):
    pass


def _tool(rel: str, label: str) -> str:
    p = TOOLS_DIR / rel
    if not p.is_file():
        raise ToolMissingError(
            f"{label} not found at {p}. Run: powershell -ExecutionPolicy Bypass -File "
            f"{PROJECT_ROOT / 'scripts' / 'get_tools.ps1'}"
        )
    return str(p)


def exiftool_path() -> str:
    return _tool("exiftool/exiftool.exe", "ExifTool")


def ffmpeg_path() -> str:
    return _tool("ffmpeg/ffmpeg.exe", "ffmpeg")


def ffprobe_path() -> str:
    return _tool("ffmpeg/ffprobe.exe", "ffprobe")


def czkawka_path() -> str:
    return _tool("czkawka/czkawka_cli.exe", "Czkawka CLI")


class ExifTool:
    """Persistent ExifTool process. Usage: `with ExifTool() as et: et.read(paths, tags)`.

    `read` returns a list aligned 1:1 with `paths`; each item is ExifTool's dict for that file
    (tag values numeric via -n) or {'SourceFile': path, 'Error': msg} when it could not be read.
    """

    def __init__(self):
        self._proc: subprocess.Popen | None = None
        self._n = 0
        self._lock = threading.Lock()

    # ---- lifecycle ----
    def start(self) -> None:
        if self._proc and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            [exiftool_path(), "-stay_open", "True", "-@", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW, cwd=str(TOOLS_DIR / "exiftool"),
        )

    def close(self) -> None:
        p, self._proc = self._proc, None
        if not p:
            return
        try:
            if p.poll() is None:
                p.stdin.write(b"-stay_open\nFalse\n-execute\n")
                p.stdin.flush()
                p.stdin.close()
                p.wait(timeout=10)
        except Exception:
            pass
        finally:
            if p.poll() is None:
                p.kill()
            try:
                p.stdout.close()
            except Exception:
                pass

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.close()

    # ---- reading ----
    def read(self, paths: list[str], tags: list[str]) -> list[dict]:
        if not paths:
            return []
        with self._lock:
            try:
                raw = self._execute(paths, tags)
            except Exception as e:  # process died / bad output: restart once, then report errors
                self.close()
                try:
                    self.start()
                    raw = self._execute(paths, tags)
                except Exception as e2:
                    self.close()
                    return [{"SourceFile": p, "Error": f"exiftool failure: {e2 or e}"} for p in paths]
        return self._align(paths, raw)

    def _execute(self, paths: list[str], tags: list[str]) -> list[dict]:
        self.start()
        self._n += 1
        n = self._n
        args = ["-charset", "utf8", "-charset", "filename=utf8", "-json", "-n", "-fast2",
                "-api", "largefilesupport=1", "-ignoreMinorErrors"]
        args += [f"-{t}" for t in tags]
        args += list(paths)
        payload = "\n".join(args) + f"\n-execute{n}\n"
        self._proc.stdin.write(payload.encode("utf-8"))
        self._proc.stdin.flush()
        marker = f"{{ready{n}}}".encode()
        chunks: list[bytes] = []
        while True:
            line = self._proc.stdout.readline()
            if not line:
                raise RuntimeError("exiftool exited unexpectedly")
            if line.strip() == marker:
                break
            chunks.append(line)
        text = b"".join(chunks).decode("utf-8", "replace").strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"bad exiftool JSON: {e}")
        return data if isinstance(data, list) else []

    @staticmethod
    def _norm(p: str) -> str:
        return os.path.normcase(p.replace("/", "\\"))

    def _align(self, paths: list[str], raw: list[dict]) -> list[dict]:
        if len(raw) == len(paths):
            return raw
        by_src = {self._norm(str(d.get("SourceFile", ""))): d for d in raw}
        return [by_src.get(self._norm(p)) or {"SourceFile": p, "Error": "no data returned"} for p in paths]
