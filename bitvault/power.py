"""Windows power helpers: keep the computer awake during jobs and optional after-run actions."""

from __future__ import annotations

import ctypes
import os
import subprocess

# Windows SetThreadExecutionState flags
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def set_keep_awake(enabled: bool, keep_display: bool = False) -> bool:
    """Prevent Windows from entering sleep while the calling thread is running."""
    if os.name != "nt":
        return False
    try:
        flags = ES_CONTINUOUS
        if enabled:
            flags |= ES_SYSTEM_REQUIRED
            if keep_display:
                flags |= ES_DISPLAY_REQUIRED
        result = ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))
        return bool(result)
    except Exception:  # noqa: BLE001
        return False


class AwakeGuard:
    """Context manager that keeps the system awake while active.

    The execution state is per-thread on Windows, so start and stop the guard
    on the same thread that performs the work.
    """

    def __init__(self, enabled: bool = True, keep_display: bool = False):
        self.enabled = enabled
        self.keep_display = keep_display
        self.active = False

    def start(self) -> bool:
        if self.enabled and not self.active:
            self.active = set_keep_awake(True, self.keep_display)
        return self.active

    def stop(self) -> None:
        if self.active:
            set_keep_awake(False)
            self.active = False

    def __enter__(self) -> "AwakeGuard":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def perform_after_action(action: str, log) -> None:
    """Run the selected Windows power action after a successful queue run."""
    if action == "Do nothing":
        return
    if os.name != "nt":
        log(f"After-run action '{action}' is only supported on Windows.")
        return
    try:
        if action == "Sleep":
            log("After-run action: putting the computer to sleep.")
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                             creationflags=CREATE_NO_WINDOW)
        elif action == "Hibernate":
            log("After-run action: hibernating the computer.")
            subprocess.Popen(["shutdown", "/h"], creationflags=CREATE_NO_WINDOW)
        elif action == "Shut down":
            log("After-run action: shutting down in 60 seconds. Cancel with: shutdown /a")
            subprocess.Popen(["shutdown", "/s", "/t", "60"], creationflags=CREATE_NO_WINDOW)
    except Exception as exc:  # noqa: BLE001
        log(f"Could not perform after-run action '{action}': {exc}")
