"""Isolated command runner using Linux bubblewrap (bwrap) + prlimit."""

from __future__ import annotations

import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SandboxConfig:
    timeout_s: float = 20.0
    cpu_seconds: int = 30
    memory_mb: int = 2048
    max_file_mb: int = 16
    max_open_files: int = 256
    max_output_bytes: int = 16384
    read_only_workspace: bool = False
    allow_network: bool = False
    extra_ro_binds: tuple[str, ...] = ()
    extra_path_dirs: tuple[str, ...] = ()


@dataclass(frozen=True)
class SandboxResult:
    exit_code: int
    output: str
    timed_out: bool = False
    truncated: bool = False


class BubblewrapSandbox:
    """Runs untrusted shell commands inside an isolated Linux namespace sandbox.

    Guarantees:
    - Isolated PID/IPC/UTS/user/mount namespaces (`--unshare-all`, `--die-with-parent`, `--new-session`).
    - No network access by default (blocks internet AND host localhost services like llama-server).
    - Minimal read-only OS binds; host `/home`, `/etc`, and host environment variables are absent.
    - Hard CPU, virtual memory, file-size, open-file limits via `prlimit`, plus wall-clock timeout
      that kills the entire PID namespace atomically.
    - Bounded output collection so noisy commands cannot OOM the host process.
    """

    def __init__(self, config: SandboxConfig | None = None) -> None:
        self.config = config or SandboxConfig()
        self._bwrap = shutil.which("bwrap")
        self._prlimit = shutil.which("prlimit")
        if not self._bwrap:
            raise RuntimeError("bubblewrap ('bwrap') not found; refusing to execute commands unsandboxed")
        if not self._prlimit:
            raise RuntimeError("'prlimit' not found; cannot enforce resource limits inside sandbox")

    def _build_cmd(self, command: str, workspace: Path, cwd_rel: Path) -> list[str]:
        cfg = self.config
        path_val = ":".join([*cfg.extra_path_dirs, "/usr/bin", "/bin"])
        cmd: list[str] = [
            self._bwrap,
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--setenv", "PATH", path_val,
            "--setenv", "HOME", "/tmp",
            "--setenv", "LANG", "C.UTF-8",
            "--setenv", "GOCACHE", "/tmp/go-cache",
            "--setenv", "GOPATH", "/tmp/go",
            "--setenv", "GOMAXPROCS", "2",
            "--setenv", "XDG_CACHE_HOME", "/tmp/cache",
        ]
        if cfg.allow_network:
            cmd.append("--share-net")

        for sys_dir in ("/usr", "/bin", "/lib", "/lib64", "/etc/alternatives", *cfg.extra_ro_binds):
            if Path(sys_dir).exists():
                cmd.extend(["--ro-bind", sys_dir, sys_dir])

        ws_bind = "--ro-bind" if cfg.read_only_workspace else "--bind"
        inside_cwd = "/workspace" if str(cwd_rel) in ("", ".") else f"/workspace/{cwd_rel.as_posix()}"
        cmd.extend([
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            ws_bind, str(workspace), "/workspace",
            "--chdir", inside_cwd,
            "--",
            self._prlimit,
            f"--as={cfg.memory_mb * 1024 * 1024}",
            f"--cpu={cfg.cpu_seconds}",
            f"--fsize={cfg.max_file_mb * 1024 * 1024}",
            f"--nofile={cfg.max_open_files}",
            "--",
            "/bin/sh", "-c", command,
        ])
        return cmd

    def run(self, command: str, workspace: str | Path, *, cwd_rel: str = ".") -> SandboxResult:
        if not command or not isinstance(command, str):
            raise ValueError("command must be a non-empty string")
        ws = Path(workspace).resolve()
        cwd_abs = (ws / cwd_rel).resolve()
        if not cwd_abs.is_relative_to(ws) or not cwd_abs.is_dir():
            raise PermissionError(f"invalid sandbox cwd outside workspace: {cwd_rel!r}")
        rel = cwd_abs.relative_to(ws)

        cmd = self._build_cmd(command, ws, rel)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

        # Drain stdout in a reader thread while capping buffered bytes so `yes` cannot OOM parent.
        cap = self.config.max_output_bytes
        buf = bytearray()
        truncated = False

        def _drain() -> None:
            nonlocal truncated
            assert proc.stdout is not None
            try:
                while True:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        break
                    if len(buf) < cap:
                        need = cap - len(buf)
                        buf.extend(chunk[:need])
                        if len(chunk) > need:
                            truncated = True
                    else:
                        truncated = True
            finally:
                proc.stdout.close()

        reader = threading.Thread(target=_drain, daemon=True)
        reader.start()

        timed_out = False
        try:
            proc.wait(timeout=self.config.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            proc.wait()
        reader.join(timeout=2.0)

        text = buf.decode("utf-8", errors="replace")
        if truncated:
            text += f"\n...[sandbox output truncated at {cap} bytes]"
        if timed_out:
            text += f"\n...[sandbox timed out after {self.config.timeout_s}s]"
        return SandboxResult(
            exit_code=proc.returncode if proc.returncode is not None else -9,
            output=text,
            timed_out=timed_out,
            truncated=truncated,
        )
