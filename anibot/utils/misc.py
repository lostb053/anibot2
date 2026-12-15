"""Process restart helper used by /restart and /gitpull."""

import os
import signal
import subprocess
import sys
from contextlib import suppress

import psutil


def restart_anibot(update_req: bool = False, hard: bool = False) -> None:
    """Restart the anibot process, optionally updating pip requirements first."""
    if update_req:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-U", "pip", "--quiet"],
            check=False,
        )
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", "requirements.txt", "--quiet"],
            check=False,
        )

    if hard:
        kill_sig = getattr(signal, "SIGUSR1", signal.SIGTERM)
        os.kill(os.getpid(), kill_sig)
        return

    proc = psutil.Process(os.getpid())
    handles: list = []
    with suppress(psutil.Error):
        handles.extend(proc.open_files())
    with suppress(psutil.Error):
        handles.extend(proc.net_connections())
    for handle in handles:
        fd = getattr(handle, "fd", -1)
        if isinstance(fd, int) and fd >= 3:
            try:
                os.close(fd)
            except OSError:
                continue
    os.execl(sys.executable, sys.executable, "-m", "anibot")  # nosec

