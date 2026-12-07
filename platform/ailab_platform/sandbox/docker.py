"""Docker-backed sandbox (runc, no network).

This is the dev stand-in for T2's OpenSandbox + gVisor path: same image, same
workspace contract, same Broker API. It deliberately uses ``--network none``
and the same 1 CPU / 1.5 GiB limits as the sandbox overlay.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from ..config import settings
from ..paths import PathError, normalize_path
from .base import (
    SANDBOX_EXPIRY_GRACE_SECONDS,
    ExecResult,
    SandboxError,
    SandboxFileNotFound,
    SandboxProvider,
    SandboxResource,
    SandboxSpec,
    lines_error,
    lines_script,
)
from .transfer import TRANSFER_SECONDS, TransferLimitError

_NAME_RE = re.compile(r"[^a-zA-Z0-9_.-]")

# PID 1 is a trusted, isolated supervisor. Exiting stops every process in the PID
# namespace; Docker --rm then removes the writable layer even if the Broker died.
EXPIRY_SUPERVISOR = """
import json, os, signal, sys, time
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
from datetime import datetime
deadline, maximum, grace = map(float, sys.argv[1:])
while time.time() < deadline:
    try:
        with open('/run/ailab-lease.json') as f:
            meta = json.loads(f.read(65536))
        if meta.get('ailab.state') == 'releasing':
            break
        expires = datetime.fromisoformat(meta['ailab.expires_at']).timestamp()
        deadline = min(expires + grace, maximum)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    time.sleep(min(1, max(0, deadline - time.time())))
os._exit(0)
"""


def _exec_tailed(args: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    """Run a command keeping only the last 128 KiB of each stream. docker exec output is untrusted
    model output; a command that spews bytes for the whole timeout must not set the size of this
    process's heap, so the streams are drained incrementally into bounded tails."""
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tails = [bytearray(), bytearray()]

    def tail(index: int) -> None:
        stream = proc.stdout if index == 0 else proc.stderr
        while chunk := stream.read(65536):
            buf = tails[index]
            buf.extend(chunk)
            del buf[:-128_000]

    threads = [threading.Thread(target=tail, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise SandboxError(f"docker command timed out: {' '.join(args[:4])}") from None
    finally:
        for thread in threads:
            thread.join(5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    return code, bytes(tails[0]), bytes(tails[1])


def _run(args: list[str], timeout: float | None = None, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, timeout=timeout, input=input_bytes)
    except FileNotFoundError as exc:
        raise SandboxError("docker CLI not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"docker command timed out: {' '.join(args[:4])}") from exc


class DockerSandbox(SandboxProvider):
    name = "docker"

    def __init__(self) -> None:
        self.image = settings.sandbox_image

    def _name(self, lease_id: str) -> str:
        return "ailab-sbx-" + _NAME_RE.sub("-", lease_id)[:48]

    def acquire(
        self,
        lease_id: str,
        image: str,
        ttl_seconds: int | None = None,
        *,
        spec: SandboxSpec | None = None,
        labels: dict[str, str] | None = None,
    ) -> str:
        name = self._name(lease_id)
        expires = int(time.time()) + (ttl_seconds or settings.sandbox_ttl_seconds) + SANDBOX_EXPIRY_GRACE_SECONDS
        spec = spec or SandboxSpec(image=image, ttl=ttl_seconds or settings.sandbox_ttl_seconds)
        args = [
            "docker",
            "run",
            "-d",
            "--rm",
            "--runtime",
            settings.sandbox_runtime,
            "--name",
            name,
            "--label",
            f"ailab.lease={lease_id}",
            "--label",
            f"ailab.expires={expires}",
            "--network",
            "none",
            "--memory",
            str(spec.memory),
            "--memory-swap",
            str(spec.memory),
            "--cpus",
            str(spec.cpu),
            "--pids-limit",
            "256",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "0",
            "--tmpfs",
            "/tmp:rw,size=256m",
            "--entrypoint",
            "python",
            image or self.image,
        ]
        # Labels survive Broker/Redis restarts. Docker labels are immutable; mutable
        # state/expiry uses a root-only file under /run, never the user workspace.
        for key, value in (labels or {}).items():
            args[-1:-1] = ["--label", f"{key}={value}"]
        args.extend(
            [
                "-I",
                "-S",
                "-u",
                "-c",
                EXPIRY_SUPERVISOR,
                str(expires),
                str(time.time() + spec.max_lifetime + SANDBOX_EXPIRY_GRACE_SECONDS),
                str(SANDBOX_EXPIRY_GRACE_SECONDS),
            ]
        )
        proc = _run(args, timeout=120)
        if proc.returncode != 0:
            raise SandboxError(f"docker run failed: {proc.stderr.decode('utf-8', 'replace')[-800:]}")
        for _ in range(40):
            state = _run(["docker", "inspect", "-f", "{{.State.Running}}", name], timeout=10)
            if state.returncode == 0 and state.stdout.decode().strip() == "true":
                return proc.stdout.decode().strip() or name
            time.sleep(0.25)
        logs = _run(["docker", "logs", "--tail", "30", name], timeout=10)
        raise SandboxError(f"sandbox did not start: {logs.stderr.decode('utf-8', 'replace')[-800:]}")

    def exec(self, sandbox_id: str, cmd: str, timeout: int) -> ExecResult:
        started = time.monotonic()
        args = [
            "docker",
            "exec",
            "-i",
            "-u",
            "10001",
            "-w",
            "/workspace",
            sandbox_id,
            "timeout",
            str(timeout),
            "bash",
            "-c",
            cmd,
        ]
        code, out, err = _exec_tailed(args, timeout + 20)
        return ExecResult(
            exit_code=code,
            stdout=out.decode("utf-8", "replace")[-128000:],
            stderr=err.decode("utf-8", "replace")[-128000:],
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    def _check_path(self, path: str) -> str:
        try:
            return normalize_path(path)
        except PathError as exc:
            raise SandboxError(str(exc)) from exc

    def put_file(self, sandbox_id: str, path: str, data: bytes) -> None:
        path = self._check_path(path)
        args = [
            "docker",
            "exec",
            "-i",
            "-u",
            "10001",
            "-w",
            "/workspace",
            sandbox_id,
            "sh",
            "-c",
            'p="$1"; parent=$(dirname "$p"); '
            'rp=$(realpath -m "$parent") || exit 1; '
            'case "$rp" in /workspace|/workspace/*) ;; *) exit 1;; esac; '
            '[ ! -L "$p" ] || exit 1; '
            'mkdir -p "$parent" && cat > "$p"',
            "sh",
            path,
        ]
        proc = _run(args, timeout=60, input_bytes=data)
        if proc.returncode != 0:
            raise SandboxError(f"put_file failed: {proc.stderr.decode('utf-8', 'replace')[-400:]}")

    def get_file(self, sandbox_id: str, path: str) -> bytes:
        path = self._check_path(path)
        proc = _run(["docker", "exec", "-u", "10001", sandbox_id, "cat", path], timeout=60)
        if proc.returncode != 0:
            raise SandboxError(f"get_file failed: {proc.stderr.decode('utf-8', 'replace')[-400:]}")
        return proc.stdout

    def put_file_from_path(self, sandbox_id: str, path: str, source: Path, *, max_bytes: int) -> None:
        path = self._check_path(path)
        script = (
            'p="$1"; parent=$(dirname "$p"); rp=$(realpath -m "$parent") || exit 1; '
            'case "$rp" in /workspace|/workspace/*) ;; *) exit 1;; esac; '
            '[ ! -L "$p" ] || exit 1; mkdir -p "$parent" || exit 1; '
            'tmp=$(mktemp "$parent/.ailab-upload.XXXXXXXX") || exit 1; '
            "trap 'rm -f \"$tmp\"' EXIT; "
            f'head -c {max_bytes + 1} > "$tmp" && [ "$(stat -c %s "$tmp")" -le {max_bytes} ] && mv -f "$tmp" "$p"'
        )
        with source.open("rb") as stream:
            if source.stat().st_size > max_bytes:
                raise TransferLimitError("file exceeds transfer limit")
            self._transfer(["docker", "exec", "-i", "-u", "10001", sandbox_id, "sh", "-c", script, "sh", path], stdin=stream)

    def get_file_to_path(self, sandbox_id: str, path: str, target: Path, *, max_bytes: int) -> None:
        path = self._check_path(path)
        q = shlex.quote(path)
        script = (
            f'parent=$(dirname {q}); rp=$(realpath -m "$parent") || exit 1; '
            'case "$rp" in /workspace|/workspace/*) ;; *) exit 1;; esac; '
            f"[ ! -L {q} ] || exit 3; "
            f"[ -e {q} ] || exit 4; "  # 4 = absent (404), 3 = present but not a regular file (400)
            f"[ -f {q} ] || exit 3; "
            f"head -c {max_bytes + 1} -- {q}"
        )
        with target.open("wb") as stream:
            try:
                self._transfer(["docker", "exec", "-u", "10001", sandbox_id, "sh", "-c", script], stdout=stream, missing_exit=4)
            except SandboxFileNotFound as exc:
                raise SandboxFileNotFound(f"no such file in the sandbox: {path}") from exc
        if target.stat().st_size > max_bytes:
            raise TransferLimitError("file exceeds transfer limit")

    def get_file_lines_to_path(self, sandbox_id: str, path: str, target: Path, *, line: int, max_bytes: int) -> None:
        # One exec whose stdout is the window: no temporary file, no second round trip.
        path = self._check_path(path)
        args = ["docker", "exec", "-u", "10001", sandbox_id, "sh", "-c", lines_script(path, line, max_bytes)]
        with target.open("wb") as stream:
            try:
                proc = subprocess.run(args, stdout=stream, stderr=subprocess.PIPE, timeout=TRANSFER_SECONDS)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SandboxError("docker file transfer failed or timed out") from exc
        if proc.returncode:
            raise lines_error(proc.returncode, path)

    @staticmethod
    def _transfer(args: list[str], *, stdin=None, stdout=None, missing_exit: int | None = None) -> None:
        try:
            # File descriptors go directly to the child: communicate() must not
            # retain an entire input or output in the Broker heap.
            proc = subprocess.run(
                args,
                stdin=stdin,
                stdout=stdout if stdout is not None else subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=TRANSFER_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxError("docker file transfer failed or timed out") from exc
        if proc.returncode:
            if missing_exit is not None and proc.returncode == missing_exit:
                raise SandboxFileNotFound("no such file in the sandbox")
            raise SandboxError("docker file transfer failed")

    def list_files(self, sandbox_id: str, path: str) -> list[dict]:
        from .file_listing import LIST_PROGRAM, parse_listing

        path = self._check_path(path)
        proc = _run(["docker", "exec", "-u", "10001", sandbox_id, "python", "-c", LIST_PROGRAM, path, "list", "500", "0"], timeout=60)
        if proc.returncode != 0:
            raise SandboxError("file enumeration failed")
        return parse_listing(proc.stdout)

    def _inspect_info(self, provider_ref: str, timeout: float = 20) -> dict | None:
        proc = _run(["docker", "inspect", provider_ref], timeout=timeout)
        if proc.returncode != 0:
            if any(s in proc.stderr.decode("utf-8", "replace").lower() for s in ("no such object:", "no such container:")):
                return None
            raise SandboxError("docker inspect failed")
        return json.loads(proc.stdout)[0]

    def inspect(self, provider_ref: str) -> SandboxResource | None:
        info = self._inspect_info(provider_ref)
        if info is None:
            return None
        labels = info["Config"].get("Labels") or {}
        running = info["State"]["Running"]
        if running:
            meta = _run(["docker", "exec", "-u", "0", provider_ref, "cat", "/run/ailab-lease.json"], timeout=20)
            if meta.returncode == 0:
                labels.update(json.loads(meta.stdout))
            elif b"No such file" not in meta.stderr:
                # PID 1 can expire between inspect and exec. Confirm its state;
                # an unavailable daemon or a live-container error is still a failure.
                current = self._inspect_info(provider_ref)
                if current is None:
                    return None
                if current["State"]["Running"]:
                    raise SandboxError("docker lease metadata unavailable")
                return SandboxResource(current["Id"], current["Config"].get("Labels") or {}, False)
        return SandboxResource(info["Id"], labels, running)

    def list_owned(self, owner: str) -> list[SandboxResource]:
        proc = _run(["docker", "ps", "-aq", "--no-trunc", "--filter", f"label=ailab.owner={owner}"], timeout=20)
        if proc.returncode != 0:
            raise SandboxError("docker list failed")
        return [resource for ref in proc.stdout.decode().split() if (resource := self.inspect(ref)) is not None]

    def update_metadata(self, provider_ref: str, labels: dict[str, str]) -> None:
        current = self.inspect(provider_ref)
        if current is None:
            raise SandboxError("sandbox disappeared")
        data = json.dumps({**current.labels, **labels}).encode()
        proc = _run(
            [
                "docker",
                "exec",
                "-i",
                "-u",
                "0",
                provider_ref,
                "sh",
                "-c",
                "umask 077; cat > /run/ailab-lease.json.tmp && mv /run/ailab-lease.json.tmp /run/ailab-lease.json",
            ],
            timeout=20,
            input_bytes=data,
        )
        if proc.returncode != 0:
            raise SandboxError("docker metadata update failed")

    def renew(self, provider_ref: str, until: datetime) -> None:
        # PID 1 reads this protected file independently of Broker reconciliation.
        self.update_metadata(provider_ref, {"ailab.expires_at": until.isoformat()})

    def release(self, sandbox_id: str) -> None:
        proc = _run(["docker", "rm", "-f", sandbox_id], timeout=60)
        error = proc.stderr.decode("utf-8", "replace").lower()
        if proc.returncode == 0 or any(s in error for s in ("no such object:", "no such container:")):
            return
        if "removal" in error and "already in progress" in error:
            deadline = time.monotonic() + 5
            while (remaining := deadline - time.monotonic()) > 0:
                if self._inspect_info(sandbox_id, timeout=min(2, remaining)) is None:
                    return
                time.sleep(min(0.2, remaining))
        raise SandboxError("docker delete failed")

    def health(self) -> bool:
        proc = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=20)
        return proc.returncode == 0
