"""Process restart helper used by /restart and /gitpull."""

import os
import signal
import subprocess
import sys
from contextlib import suppress

import psutil


def _update_requirements() -> None:
    """Upgrade pip and install requirements.txt (failures are ignored; the restart goes on)."""
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-U", "pip", "--quiet"],
        check=False,
    )
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-r", "requirements.txt", "--quiet"],
        check=False,
    )


def _close_inherited_handles() -> None:
    """Close this process's open files and sockets (fd 3 and up) so exec doesn't leak them."""
    proc = psutil.Process(os.getpid())
    handles: list = []
    with suppress(psutil.Error):
        handles.extend(proc.open_files())
    with suppress(psutil.Error):
        handles.extend(proc.net_connections())
    for handle in handles:
        fd = getattr(handle, "fd", -1)
        if isinstance(fd, int) and fd >= 3:
            with suppress(OSError):
                os.close(fd)


def restart_anibot(update_req: bool = False, hard: bool = False) -> None:
    """Restart the anibot process, optionally updating pip requirements first."""
    if update_req:
        _update_requirements()

    if hard:
        kill_sig = getattr(signal, "SIGUSR1", signal.SIGTERM)
        os.kill(os.getpid(), kill_sig)
        return

    _close_inherited_handles()
    os.execl(sys.executable, sys.executable, "-m", "anibot")  # nosec
