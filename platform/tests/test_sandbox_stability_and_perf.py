"""Regression tests for sandbox/broker stability and performance improvements."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from redis.exceptions import TimeoutError as RedisTimeoutError

from ailab_platform.adapters.lease_store_redis import RedisLeaseStore
from ailab_platform.broker.render import LibraryRenderer
from ailab_platform.broker.service import LeaseError
from ailab_platform.config import settings
from ailab_platform.domain.admission import LeasePrincipal
from ailab_platform.sandbox.base import ExecResult, SandboxError, SandboxSpec
from ailab_platform.sandbox.opensandbox import OpenSandboxProvider

from .test_broker_lease import _ApiStub, _manager, _manager_with
from .test_sandbox_file_transfers import Sandbox, links, opensandbox


def test_cleanup_skips_inflight_creation_without_blocking_on_stripe():
    manager, provider, _ = _manager()
    manager._ensure_started()
    started = threading.Event()
    release_prepare = threading.Event()
    orig_list_owned = provider.list_owned

    def slow_prepare(lease):
        started.set()
        assert release_prepare.wait(5), "prepare was not released"

    def list_with_booting(owner):
        return [replace(r, running=False) for r in orig_list_owned(owner)]

    provider.list_owned = list_with_booting
    spec = SandboxSpec(image="test-office", ttl=60, max_lifetime=120)
    holder = {}

    def run_acquire():
        holder["handle"] = manager.acquire(spec, LeasePrincipal("u1", "r1"), wait_seconds=0, prepare=slow_prepare)

    worker = threading.Thread(target=run_acquire, daemon=True)
    worker.start()
    try:
        assert started.wait(5)
        t0 = time.monotonic()
        manager.cleanup_once()
        elapsed = time.monotonic() - t0
        # Must not block on acquire's stripe lock while prepare is running.
        assert elapsed < 0.5
    finally:
        release_prepare.set()
        worker.join(5)
    assert manager.get(holder["handle"])["state"] == "active"
    assert provider.released == []


def test_cleanup_rechecks_stale_nonrunning_standby_and_idle_before_killing(monkeypatch):
    manager, provider, _ = _manager()
    execute = provider.exec
    monkeypatch.setattr(
        provider,
        "exec",
        lambda ref, command, timeout: (
            SimpleNamespace(exit_code=0, stdout='{"tmp_used":0}')
            if "warmup.fodt" in command or "render_sandbox_health.py" in command
            else execute(ref, command, timeout)
        ),
    )
    spec = LibraryRenderer(manager)._spec()
    lease_id = manager.create_standby(spec)
    orig_list = provider.list_owned
    monkeypatch.setattr(provider, "list_owned", lambda owner: [replace(r, running=False) for r in orig_list(owner)])

    # Standby survives stale running=False because inspect() confirms running=True.
    manager.cleanup_once()
    assert manager.store.get(lease_id)["state"] == "standby"
    assert provider.released == []

    # Same for user-bound idle render lease.
    handle = manager.adopt_standby(spec, LeasePrincipal("user_a", "preview:a", system=True), lambda _: None)
    gen = manager.store.get(lease_id)["render_generation"]
    assert handle and manager.finish_render(handle, run_id="preview:a", generation=gen, success=True)
    assert manager.store.get(lease_id)["state"] == "idle"
    manager.cleanup_once()
    assert manager.store.get(lease_id)["state"] == "idle"
    assert provider.released == []


def test_cleanup_does_not_create_orphan_for_concurrently_released_lease(monkeypatch):
    manager, provider, _ = _manager()
    events = []
    manager.platform.append_event = lambda *a, **k: events.append((a, k)) or {}
    lease = manager.create("run_race")
    stale_snapshot = provider.list_owned(manager.owner)
    manager.release(lease["lease_id"])
    events.clear()

    # Provider listing lags behind the concurrent release, while inspect() confirms absence.
    monkeypatch.setattr(provider, "list_owned", lambda owner: stale_snapshot)
    manager.cleanup_once()

    orphans = [row for row in manager.store.all() if row["lease_id"].startswith("orphan_")]
    assert orphans == []
    assert events == []


def test_delete_resource_skips_released_event_for_render_and_orphan_leases(monkeypatch):
    manager, provider, _ = _manager()
    events = []
    manager.platform.append_event = lambda *a, **k: events.append((a, k)) or {}
    execute = provider.exec
    monkeypatch.setattr(
        provider,
        "exec",
        lambda ref, command, timeout: (
            SimpleNamespace(exit_code=0, stdout='{"tmp_used":0}')
            if "warmup.fodt" in command or "render_sandbox_health.py" in command
            else execute(ref, command, timeout)
        ),
    )
    spec = LibraryRenderer(manager)._spec()
    standby_id = manager.create_standby(spec)
    manager.release(standby_id)
    assert events == []

    # Orphan resource with empty run_id also skips append_event.
    provider.acquire("orphan_ref", "img", labels={"ailab.owner": manager.owner})
    manager.cleanup_once()
    assert events == []

    # Normal Work lease still emits sandbox.released.
    work = manager.create("run_work")
    events.clear()
    manager.release(work["lease_id"])
    assert len(events) == 1
    assert events[0][0][:2] == ("run_work", "sandbox.released")


def test_heartbeat_retries_recovery_when_cleanup_fails_transiently_after_claim(monkeypatch):
    manager, _, _ = _manager()
    monkeypatch.setattr(settings, "broker_lock_ttl_seconds", 0.09)
    manager._ensure_started()
    # Drop lock so heartbeat sees missing ownership.
    manager.store.release_owner(manager._token)

    attempts = {"cleanup": 0}
    orig_cleanup = manager.cleanup_once

    def flaky_cleanup():
        attempts["cleanup"] += 1
        if attempts["cleanup"] == 1:
            raise RedisTimeoutError("transient redis timeout")
        return orig_cleanup()

    monkeypatch.setattr(manager, "cleanup_once", flaky_cleanup)
    manager.start_cleanup_thread()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not manager.is_ready():
            time.sleep(0.02)
        assert attempts["cleanup"] >= 2
        assert manager.is_ready()
        assert manager._recovering is False
    finally:
        manager.close()


def test_expired_and_aged_same_user_idle_render_is_reclaimed_not_429(monkeypatch):
    monkeypatch.setattr(settings, "max_sandboxes", 2)
    monkeypatch.setattr(settings, "sandbox_render_reserved_slots", 1)
    monkeypatch.setattr(settings, "sandbox_render_memory_bytes", 1024**3)
    manager, provider, _ = _manager()
    execute = provider.exec
    monkeypatch.setattr(
        provider,
        "exec",
        lambda ref, command, timeout: (
            SimpleNamespace(exit_code=0, stdout='{"tmp_used":0}')
            if "warmup.fodt" in command or "render_sandbox_health.py" in command
            else execute(ref, command, timeout)
        ),
    )
    spec = LibraryRenderer(manager)._spec()
    owner = LeasePrincipal("user_a", "preview:1", system=True)
    first, _ = manager.acquire_render(spec, owner, lambda _: None)
    gen = manager.store.get(first.lease_id)["render_generation"]
    assert manager.finish_render(first, run_id="preview:1", generation=gen, success=True)

    # Expire user_a's idle lease; acquire_render must reclaim it and succeed rather than 429 render_busy.
    lease = manager.store.get(first.lease_id)
    lease["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    manager._save(lease)

    second, source = manager.acquire_render(spec, LeasePrincipal("user_a", "preview:2", system=True), lambda _: None)
    assert source == "cold" and second.lease_id != first.lease_id
    assert first.lease_id in provider.released

    # Aged-out same-user idle lease must also be reclaimed.
    gen2 = manager.store.get(second.lease_id)["render_generation"]
    assert manager.finish_render(second, run_id="preview:2", generation=gen2, success=True)
    manager._render_birth[second.lease_id] = time.monotonic() - settings.render_max_age_seconds - 5

    third, source3 = manager.acquire_render(spec, LeasePrincipal("user_a", "preview:3", system=True), lambda _: None)
    assert source3 == "cold" and third.lease_id != second.lease_id
    assert second.lease_id in provider.released
    manager.release(third)


def test_create_standby_uses_single_renew_and_combined_warmup_baseline_exec(monkeypatch):
    manager, provider, _ = _manager()
    monkeypatch.setattr(provider, "office_listener", True)
    renews = []
    execs = []
    orig_renew = provider.renew

    def spy_renew(ref, until):
        renews.append(until)
        return orig_renew(ref, until)

    def spy_exec(ref, cmd, timeout):
        execs.append(cmd)
        return ExecResult(0, '{"tmp_used": 1234}\n', "", 1)

    monkeypatch.setattr(provider, "renew", spy_renew)
    monkeypatch.setattr(provider, "exec", spy_exec)
    spec = LibraryRenderer(manager)._spec()
    lease_id = manager.create_standby(spec)

    assert len(renews) == 1
    assert len(execs) == 1
    assert "warmup.fodt" in execs[0] and "render_sandbox_health.py baseline" in execs[0]
    assert manager.store.get(lease_id)["render_tmp_baseline"] == 1234
    manager.release(lease_id)

    # Exit code 22 maps specifically to baseline failure, exit code 1 to warmup failure.
    monkeypatch.setattr(provider, "exec", lambda *_: ExecResult(22, "", "", 1))
    with pytest.raises(LeaseError, match="baseline"):
        manager.create_standby(spec)
    monkeypatch.setattr(provider, "exec", lambda *_: ExecResult(1, "", "", 1))
    with pytest.raises(LeaseError, match="warmup"):
        manager.create_standby(spec)


def test_opensandbox_put_files_batches_guard_and_upload_and_blocks_symlinks(tmp_path, monkeypatch):
    box = Sandbox(tmp_path)
    provider = opensandbox(box, monkeypatch)
    write_batches = []
    files_api = provider._sandbox("sbx").files

    def write_files(entries):
        write_batches.append([e.path for e in entries])
        for entry in entries:
            files_api.write_file(entry.path, entry.data, entry.mode)

    files_api.write_files = write_files
    for name in ("opensandbox", "opensandbox.models", "opensandbox.models.filesystem"):
        if name not in __import__("sys").modules:
            monkeypatch.setitem(__import__("sys").modules, name, ModuleType(name))
    __import__("sys").modules["opensandbox.models.filesystem"].WriteEntry = lambda **kw: SimpleNamespace(**kw)

    provider.put_files(
        "sbx",
        {
            "/workspace/.ailab/view-1/a.py": b"print('a')",
            "/workspace/.ailab/view-1/b.py": b"print('b')",
            "/workspace/.ailab/view-1/c.py": b"print('c')",
        },
    )
    # 1 exec for mkdir -p of the new parent dir, 1 batched write_files call for all 3 files.
    assert len(provider.execs) == 1
    assert len(write_batches) == 1 and len(write_batches[0]) == 3
    assert box.local("/workspace/.ailab/view-1/c.py").read_bytes() == b"print('c')"

    # Symlink escape in parent or target is refused.
    links(box)
    with pytest.raises(SandboxError, match="symlink"):
        provider.put_files(
            "sbx",
            {
                "/workspace/escape/a.txt": b"x",
                "/workspace/escape/b.txt": b"y",
            },
        )
    assert not (box.root / "outside" / "a.txt").exists()


def test_opensandbox_remove_dir_uses_file_api_with_shell_fallback(tmp_path, monkeypatch):
    import shutil

    box = Sandbox(tmp_path)
    provider = opensandbox(box, monkeypatch)
    target = box.local("/workspace/.ailab/view-abc")
    target.mkdir(parents=True)
    (target / "f.txt").write_bytes(b"ok")

    deleted_calls = []
    files_api = provider._sandbox("sbx").files

    def delete_directories(paths):
        deleted_calls.append(paths)
        for p in paths:
            shutil.rmtree(box.local(p))

    files_api.delete_directories = delete_directories
    provider.remove_dir("sbx", "/workspace/.ailab/view-abc")
    assert deleted_calls == [["/workspace/.ailab/view-abc"]]
    assert provider.execs == []
    assert not target.exists()

    # API failure falls back to shell rm -rf.
    target2 = box.local("/workspace/.ailab/view-def")
    target2.mkdir(parents=True)
    files_api.delete_directories = lambda _: (_ for _ in ()).throw(RuntimeError("api err"))
    provider.remove_dir("sbx", "/workspace/.ailab/view-def")
    assert len(provider.execs) == 1 and "rm -rf" in provider.execs[0]
    assert not target2.exists()


def test_opensandbox_download_and_commit_avoid_duplicate_file_size(tmp_path, monkeypatch):
    from ailab_platform.storage import LocalStorage

    api = _ApiStub({}, [])
    manager, provider, _ = _manager_with(api)
    manager.storage = LocalStorage(tmp_path / "objects")
    lease = manager.create("run-dedup")
    provider.put_file(lease["sandbox_id"], "/workspace/outputs/out.bin", b"hello")

    # Simulate OpenSandbox's checks_size_before_download=True where get_file_to_path calls file_size once.
    size_calls = []
    orig_file_size = provider.file_size
    orig_get_to_path = provider.get_file_to_path

    def spy_file_size(sid, path):
        size_calls.append(path)
        return orig_file_size(sid, path)

    def osb_get_to_path(sid, path, target, *, max_bytes):
        if provider.file_size(sid, path) > max_bytes:
            raise SandboxError("too big")
        return orig_get_to_path(sid, path, target, max_bytes=max_bytes)

    monkeypatch.setattr(provider, "checks_size_before_download", True)
    monkeypatch.setattr(provider, "file_size", spy_file_size)
    monkeypatch.setattr(provider, "get_file_to_path", osb_get_to_path)

    result = manager.commit(lease["lease_id"], "/workspace/outputs/out.bin")
    assert result["size"] == 5
    # Previously called 3 times (commit + _download + get_file_to_path); now exactly once.
    assert len(size_calls) == 1


def test_opensandbox_sandbox_cache_closes_duplicate_and_cancel_interrupts_all(monkeypatch):
    provider = OpenSandboxProvider.__new__(OpenSandboxProvider)
    provider._lock = threading.Lock()
    provider._cache = {}
    provider._executions = {"sbx": {"e1", "e2"}}
    provider._config = object()
    provider._health_http = None

    closed = []
    first = SimpleNamespace(id="sbx", close=lambda: closed.append("first"))
    second = SimpleNamespace(id="sbx", close=lambda: closed.append("second"))
    gate = threading.Event()
    calls = {"n": 0}

    def slow_connect(sid, connection_config=None):
        calls["n"] += 1
        if calls["n"] == 1:
            gate.wait(2)
            return first
        return second

    provider._SandboxSync = SimpleNamespace(connect=slow_connect)
    results = []
    t = threading.Thread(target=lambda: results.append(provider._sandbox("sbx")))
    t.start()
    time.sleep(0.05)
    winner = provider._sandbox("sbx")
    gate.set()
    t.join(2)
    assert winner is second
    assert results == [second]
    assert closed == ["first"]

    # cancel_exec interrupts every execution even when one raises.
    interrupted = []

    def interrupt(eid):
        interrupted.append(eid)
        if eid == "e1":
            raise RuntimeError("already finished")

    provider._cache["sbx"] = SimpleNamespace(
        commands=SimpleNamespace(interrupt=interrupt),
        close=lambda: closed.append("broken") or (_ for _ in ()).throw(RuntimeError("close boom")),
    )
    with pytest.raises(SandboxError, match="interrupt failed"):
        provider.cancel_exec("sbx")
    assert set(interrupted) == {"e1", "e2"}

    # _forget swallows close errors cleanly.
    provider._forget("sbx")
    assert provider._cache == {}

    # health() reuses a pooled trust_env=False client and close() tears it down.
    fake_client = MagicMock()
    fake_client.get.return_value = SimpleNamespace(status_code=200)
    provider._health_http = fake_client
    assert provider.health() is True
    assert provider.health() is True
    assert fake_client.get.call_count == 2
    provider._manager = MagicMock()
    provider.close()
    assert fake_client.close.call_count == 1
    assert provider._manager.close.call_count == 1


def test_work_view_listener_touch_is_atomic(tmp_path, monkeypatch):
    from ailab_platform.sandbox_tools import work_view_listener

    monkeypatch.setattr(work_view_listener, "ROOT", tmp_path / "listener")
    work_view_listener.touch()
    val = float((work_view_listener.ROOT / "activity").read_text(encoding="ascii"))
    assert val > 0
    assert [p.name for p in work_view_listener.ROOT.iterdir()] == ["activity"]


def test_redis_lease_store_delete_removes_from_live_set():
    client = MagicMock()
    client.eval.return_value = 1
    store = RedisLeaseStore(client, "owner-1")
    assert store.delete("lease_1", 2) is True
    script, numkeys, key, live_key, lease_id, version = client.eval.call_args.args
    assert numkeys == 2
    assert key == store.key and live_key == store.live_key
    assert lease_id == "lease_1" and version == 2
    assert "SREM" in script and "HDEL" in script
