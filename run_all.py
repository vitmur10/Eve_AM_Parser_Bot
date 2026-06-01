#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio
import contextlib
import os
import signal
import sys
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parent
MANAGER_LOCK = ROOT / "manager_bot.lock"


async def _cleanup_old_manager_bot() -> None:
    if not MANAGER_LOCK.exists():
        return
    pid_txt = MANAGER_LOCK.read_text(encoding="utf-8").strip()
    if pid_txt.isdigit():
        pid = int(pid_txt)
        try:
            os.kill(pid, 0)
            os.kill(pid, signal.SIGTERM)
            await asyncio.sleep(0.4)
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    MANAGER_LOCK.unlink(missing_ok=True)


async def _stream_output(name: str, stream: asyncio.StreamReader) -> None:
    while True:
        line = await stream.readline()
        if not line:
            break
        text = line.decode("utf-8", errors="replace").rstrip("\n")
        print(f"[{name}] {text}")


async def _start_proc(name: str, script: str) -> Tuple[str, asyncio.subprocess.Process]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    return name, proc


async def main() -> None:
    await _cleanup_old_manager_bot()

    services = [
        ("aggregator", "tg_aggregator.py"),
        ("manager_bot", "manager_bot.py"),
    ]

    started: List[Tuple[str, asyncio.subprocess.Process]] = []
    stream_tasks: List[asyncio.Task] = []

    try:
        for name, script in services:
            svc_name, proc = await _start_proc(name, script)
            started.append((svc_name, proc))
            if proc.stdout is not None:
                stream_tasks.append(asyncio.create_task(_stream_output(svc_name, proc.stdout)))

        wait_tasks = [asyncio.create_task(proc.wait()) for _, proc in started]
        done, pending = await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)

        for task in done:
            code = task.result()
            if code != 0:
                print(f"Service exited with code {code}. Shutting down all services...")

        for task in pending:
            task.cancel()

    except KeyboardInterrupt:
        pass
    finally:
        for _, proc in started:
            if proc.returncode is None:
                proc.send_signal(signal.SIGTERM)

        await asyncio.sleep(0.5)

        for _, proc in started:
            if proc.returncode is None:
                proc.kill()

        for _, proc in started:
            with contextlib.suppress(Exception):
                await proc.wait()

        for task in stream_tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
