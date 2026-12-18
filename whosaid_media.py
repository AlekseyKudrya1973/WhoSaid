# -*- coding: utf-8 -*-
"""Медиа WhoSaid: параметры файла, звук и кадры для предпросмотра."""
from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

import whosaid_core as core


@dataclass
class MediaInfo:
    duration: float
    width: int
    height: int
    fps: float
    has_video: bool
    has_audio: bool


def probe_media(path: str | Path) -> MediaInfo:
    """Узнать длительность, размер и наличие звука через PyAV."""
    import av

    path = Path(path)
    with av.open(str(path)) as container:
        duration = (float(container.duration) / 1_000_000.0
                    if container.duration else 0.0)
        video = next((s for s in container.streams if s.type == "video"), None)
        audio = next((s for s in container.streams if s.type == "audio"), None)
        width = int(getattr(video.codec_context, "width", 0) or 0) if video else 0
        height = int(getattr(video.codec_context, "height", 0) or 0) if video else 0
        fps = float(video.average_rate) if video and video.average_rate else 0.0
        if duration <= 0:
            for stream in container.streams:
                if stream.duration and stream.time_base:
                    duration = max(duration, float(stream.duration * stream.time_base))
    return MediaInfo(
        duration=max(0.0, duration),
        width=width,
        height=height,
        fps=fps,
        has_video=video is not None and width > 0 and height > 0,
        has_audio=audio is not None,
    )


def extract_audio(source: str | Path, target: str | Path) -> Path:
    """Достать звук для прослушивания (WAV 48 кГц, стерео)."""
    source, target = Path(source), Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(core.find_ffmpeg()), "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source), "-vn", "-sn", "-dn", "-map", "0:a:0",
        "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(target),
    ]
    completed = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0 or not target.is_file():
        raise RuntimeError(
            "Не удалось подготовить звук: "
            + (completed.stderr.strip() or f"код {completed.returncode}"))
    return target


def preview_size(info: MediaInfo, max_width: int = 640) -> tuple[int, int]:
    if not info.has_video or info.width <= 0 or info.height <= 0:
        return 0, 0
    width = min(max_width, info.width)
    height = max(2, int(round(info.height * width / info.width / 2)) * 2)
    return width, height


def extract_frame(source: str | Path, at: float, info: MediaInfo) -> bytes | None:
    """Один кадр в RGB для паузы/перемотки."""
    if not info.has_video:
        return None
    width, height = preview_size(info)
    if not width or not height:
        return None
    at = max(0.0, min(max(0.0, info.duration - 0.02), float(at)))
    cmd = [
        str(core.find_ffmpeg()), "-hide_banner", "-loglevel", "error",
        "-ss", f"{at:.3f}", "-i", str(source), "-frames:v", "1",
        "-vf", f"scale={width}:{height}", "-an", "-sn", "-dn",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    completed = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    expected = width * height * 3
    if completed.returncode != 0 or len(completed.stdout) < expected:
        return None
    return completed.stdout[:expected]


class FrameDecoder:
    """Поток кадров ffmpeg для воспроизведения ролика."""

    def __init__(self, source: str | Path, start: float, info: MediaInfo) -> None:
        self.source = Path(source)
        self.start_time = max(0.0, float(start))
        self.info = info
        self.width, self.height = preview_size(info)
        self.fps = max(1.0, float(info.fps or 25.0))
        self.frame_size = self.width * self.height * 3
        self.frames: list[tuple[float, bytes]] = []
        self.condition = threading.Condition()
        self.stop_event = threading.Event()
        self.process: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> bool:
        if not self.info.has_video or self.frame_size <= 0:
            return False
        self.stop()
        cmd = [
            str(core.find_ffmpeg()), "-hide_banner", "-loglevel", "error",
            "-ss", f"{self.start_time:.3f}", "-i", str(self.source),
            "-vf", f"scale={self.width}:{self.height}", "-an", "-sn", "-dn",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]
        try:
            self.process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            self.process = None
            return False
        if self.process.stdout is None:
            self.stop()
            return False
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._reader, args=(self.process,),
                                       daemon=True)
        self.thread.start()
        return True

    def _reader(self, process: subprocess.Popen) -> None:
        index = 0
        stream = process.stdout
        try:
            while not self.stop_event.is_set() and stream is not None:
                data = stream.read(self.frame_size)
                if len(data) < self.frame_size:
                    break
                with self.condition:
                    while len(self.frames) >= 50 and not self.stop_event.is_set():
                        self.condition.wait(0.1)
                    if self.stop_event.is_set():
                        break
                    self.frames.append((self.start_time + index / self.fps, data))
                    self.condition.notify_all()
                index += 1
        except Exception:                              # noqa: BLE001
            pass
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:                      # noqa: BLE001
                    pass

    def take(self, at: float) -> bytes | None:
        latest = None
        with self.condition:
            while self.frames and self.frames[0][0] <= at + 0.005:
                _stamp, data = self.frames.pop(0)
                latest = data
            self.condition.notify_all()
        return latest

    def stop(self) -> None:
        self.stop_event.set()
        with self.condition:
            self.frames.clear()
            self.condition.notify_all()
        process = self.process
        self.process = None
        if process is not None:
            try:
                process.kill()
            except Exception:                          # noqa: BLE001
                pass
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except Exception:                          # noqa: BLE001
                pass
            try:
                process.wait(timeout=1.0)
            except Exception:                          # noqa: BLE001
                pass
        thread = self.thread
        self.thread = None
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=1.0)
            except Exception:                          # noqa: BLE001
                pass


class AudioPlayer:
    """Прослушивание WAV через sounddevice (без ffmpeg в момент игры)."""

    def __init__(self) -> None:
        self.handle = None
        self.stream = None
        self.path: Path | None = None
        self.duration = 0.0
        self.paused = False

    def playing(self) -> bool:
        if self.stream is None:
            return False
        try:
            return bool(self.stream.active)
        except Exception:                              # noqa: BLE001
            return False

    def play(self, path: str | Path, start: float = 0.0) -> None:
        self.stop()
        import soundfile

        self.handle = soundfile.SoundFile(str(path))
        self.path = Path(path)
        self.duration = len(self.handle) / max(self.handle.samplerate, 1)
        if start > 0:
            self.handle.seek(int(min(float(start), self.duration) * self.handle.samplerate))
        self.paused = False
        self._start_stream()

    def _start_stream(self) -> None:
        import sounddevice as sd

        self.stream = sd.OutputStream(
            samplerate=self.handle.samplerate,
            channels=self.handle.channels,
            blocksize=2048,
            callback=self._callback,
        )
        self.stream.start()

    def _callback(self, outdata, frames, _time, _status) -> None:
        data = self.handle.read(frames, dtype="float32", always_2d=True)
        if len(data) < frames:
            outdata[:len(data)] = data
            outdata[len(data):] = 0
            import sounddevice as sd

            raise sd.CallbackStop
        outdata[:] = data

    def position(self) -> float:
        if self.handle is None:
            return 0.0
        try:
            return self.handle.tell() / max(self.handle.samplerate, 1)
        except Exception:                              # noqa: BLE001
            return 0.0

    def seek(self, seconds: float) -> None:
        if self.handle is None:
            return
        try:
            self.handle.seek(int(max(0.0, float(seconds)) * self.handle.samplerate))
        except Exception:                              # noqa: BLE001
            return

    def pause(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:                          # noqa: BLE001
                pass
            self.stream = None
        self.paused = self.handle is not None

    def resume(self) -> None:
        if self.handle is None or self.playing():
            return
        self.paused = False
        self._start_stream()

    def stop(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:                          # noqa: BLE001
                pass
            self.stream = None
        if self.handle is not None:
            try:
                self.handle.close()
            except Exception:                          # noqa: BLE001
                pass
            self.handle = None
        self.path = None
        self.paused = False
