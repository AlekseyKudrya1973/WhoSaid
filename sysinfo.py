"""Сведения о машине и текущая загрузка процессора/видеокарты (без сторонних пакетов)."""
from __future__ import annotations

import ctypes
import os
import subprocess

CREATE_NO_WINDOW = 0x08000000


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_ulong),
        ("memory_load", ctypes.c_ulong),
        ("total_phys", ctypes.c_ulonglong),
        ("avail_phys", ctypes.c_ulonglong),
        ("total_page", ctypes.c_ulonglong),
        ("avail_page", ctypes.c_ulonglong),
        ("total_virtual", ctypes.c_ulonglong),
        ("avail_virtual", ctypes.c_ulonglong),
        ("avail_extended", ctypes.c_ulonglong),
    ]


class _FileTime(ctypes.Structure):
    _fields_ = [("low", ctypes.c_ulong), ("high", ctypes.c_ulong)]

    def value(self) -> int:
        return (self.high << 32) | self.low


def cpu_name() -> str:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            name = str(winreg.QueryValueEx(key, "ProcessorNameString")[0])
            return " ".join(name.split())
    except OSError:
        return "процессор"


def cores() -> int:
    return os.cpu_count() or 1


def ram_gb() -> float:
    status = _MemoryStatus()
    status.length = ctypes.sizeof(_MemoryStatus)
    try:
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.total_phys / (1024 ** 3)
    except Exception:                                  # noqa: BLE001
        return 0.0


def gpu_name() -> str:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                             capture_output=True, timeout=8, creationflags=CREATE_NO_WINDOW)
        lines = out.stdout.decode("utf-8", "replace").strip().splitlines()
        if lines:
            return lines[0].strip()
    except Exception:                                  # noqa: BLE001
        pass
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "(Get-CimInstance Win32_VideoController).Name"],
                             capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)
        lines = [line.strip() for line in out.stdout.decode("utf-8", "replace").splitlines()
                 if line.strip()]
        if lines:
            return lines[0]
    except Exception:                                  # noqa: BLE001
        pass
    return "видеокарта"


class Load:
    """Загрузка ЦП и ГП в процентах; ЦП считается по разнице времён."""

    def __init__(self) -> None:
        self._prev = self._times()

    @staticmethod
    def _times() -> tuple[int, int, int]:
        idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
        try:
            ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel),
                                                  ctypes.byref(user))
        except Exception:                              # noqa: BLE001
            return 0, 0, 0
        return idle.value(), kernel.value(), user.value()

    def cpu(self) -> float:
        idle, kernel, user = self._times()
        prev_idle, prev_kernel, prev_user = self._prev
        self._prev = (idle, kernel, user)
        total = (kernel - prev_kernel) + (user - prev_user)
        if total <= 0:
            return 0.0
        busy = total - (idle - prev_idle)
        return max(0.0, min(100.0, busy / total * 100.0))

    @staticmethod
    def gpu() -> float | None:
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu",
                                  "--format=csv,noheader,nounits"],
                                 capture_output=True, timeout=8,
                                 creationflags=CREATE_NO_WINDOW)
            text = out.stdout.decode("utf-8", "replace").strip().splitlines()
            if text:
                return max(0.0, min(100.0, float(text[0].strip())))
        except Exception:                              # noqa: BLE001
            return None
        return None


def summary() -> str:
    return (f"{cpu_name()} · {cores()} потоков · {ram_gb():.0f} ГБ ОЗУ · {gpu_name()}")
