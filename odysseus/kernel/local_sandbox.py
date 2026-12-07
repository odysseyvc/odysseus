"""Hardened Local Docker Sandbox — Zero-Vendor Execution Alternative to E2B.

Runs Python scripts locally on the host VPS inside an ephemeral, tightly-locked Docker container:
  * `--network none`           no outbound internet access unless explicitly opted in
  * `--read-only`              immutable root filesystem + size-capped `--tmpfs /tmp`
  * `--cap-drop=ALL`           drops every Linux kernel capability
  * `--security-opt no-new-privileges` prevents setuid privilege escalation
  * `--memory`, `--cpus`, `--pids-limit` bounds resource & fork-bomb abuse
  * Zero host env leakage      never forwards host `.env` secrets into container env

Implements the exact `sandbox.Backend` protocol (`async def run(...) -> Ran`) so `CodeRunner`
works identically with local Docker or E2B.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from ..sandbox import FILES_IN, FILES_OUT, IN_DIR, MAX_FILE, MAX_OUTPUT, OUT_DIR, RUN_S, Ran


class LocalDockerSandbox:
    """Hardened ephemeral Docker container implementing Odysseus's `sandbox.Backend` protocol."""

    documents = False
    lasting = False
    run_s = RUN_S

    def __init__(
        self,
        *,
        image: str = "python:3.12-slim",
        memory: str = "512m",
        cpus: str = "1.0",
        pids_limit: int = 128,
        network: bool = False,
        docker_bin: str = "docker",
    ):
        self.image = str(image or "python:3.12-slim").strip()
        self.memory = str(memory or "512m").strip()
        self.cpus = str(cpus or "1.0").strip()
        self.pids_limit = max(16, int(pids_limit))
        self.network = bool(network)
        self.docker_bin = str(docker_bin or "docker").strip()

    @staticmethod
    def is_available(docker_bin: str = "docker") -> bool:
        return bool(shutil.which(docker_bin))

    def build_docker_cmd(self, in_dir: Path, out_dir: Path, script_path: Path) -> list[str]:
        return [
            self.docker_bin,
            "run",
            "--rm",
            "--network",
            "bridge" if self.network else "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=128m",
            "--memory",
            self.memory,
            "--cpus",
            self.cpus,
            "--pids-limit",
            str(self.pids_limit),
            "--cap-drop=ALL",
            "--security-opt",
            "no-new-privileges",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            f"ODYSSEUS_IN={IN_DIR}",
            "-e",
            f"ODYSSEUS_OUT={OUT_DIR}",
            "-v",
            f"{in_dir}:{IN_DIR}:ro",
            "-v",
            f"{out_dir}:{OUT_DIR}:rw",
            "-v",
            f"{script_path}:/home/user/run.py:ro",
            "-w",
            "/tmp",
            self.image,
            "python3",
            "/home/user/run.py",
        ]

    async def run(
        self,
        code: str,
        files: list[tuple[str, bytes]],
        seconds: int = RUN_S,
        look: bool = False,
    ) -> Ran:
        t0 = time.monotonic()
        work = Path(tempfile.mkdtemp(prefix="ody_sandbox_"))
        in_dir = work / "in"
        out_dir = work / "out"
        in_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        script = work / "run.py"
        script.write_text(str(code or ""), encoding="utf-8")

        for name, raw in (files or [])[:FILES_IN]:
            safe = os.path.basename(str(name or "input.bin")).strip() or "input.bin"
            (in_dir / safe).write_bytes(bytes(raw)[:MAX_FILE])

        cmd = self.build_docker_cmd(in_dir, out_dir, script)
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=max(5, int(seconds)))
            except asyncio.TimeoutError:
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                return Ran(
                    stdout="",
                    stderr="",
                    error=f"Timed out after {seconds}s",
                    seconds=round(time.monotonic() - t0, 3),
                )

            stdout = raw_out.decode("utf-8", errors="replace")[:MAX_OUTPUT]
            stderr = raw_err.decode("utf-8", errors="replace")[:MAX_OUTPUT]
            error = ""
            if proc.returncode != 0:
                error = (stderr.strip().splitlines()[-1] if stderr.strip() else f"Exit code {proc.returncode}")[:300]

            made: list[tuple[str, bytes]] = []
            for p in sorted(out_dir.iterdir()):
                if p.is_file():
                    data = p.read_bytes()
                    if len(data) <= MAX_FILE:
                        made.append((p.name, data))
                    if len(made) >= FILES_OUT:
                        break
            return Ran(
                stdout=stdout,
                stderr=stderr,
                error=error,
                made=made,
                seconds=round(time.monotonic() - t0, 3),
            )
        finally:
            shutil.rmtree(work, ignore_errors=True)
