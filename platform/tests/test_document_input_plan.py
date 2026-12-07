"""Whole-file packing and persisted preparation budgets, without implicit OCR/rendering."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from ailab_platform.api.document_input_plan import prepare
from ailab_platform.api.document_preparation import bind, get_preparation, start_budget
from ailab_platform.catalog import ModelSpec
from ailab_platform.db import SessionLocal, init_db
from ailab_platform.domain.document_input_plan import choose_inline
from ailab_platform.models import DocumentPreparation, OutboxMessage, Run, User, new_id
from ailab_platform.storage import get_storage
from tests.test_native_document_scopes import make_file


def item(identity, ordinal, *, tokens=1000, images=0, eligible=True, document_images=None):
    return {
        "file_id": identity,
        "ordinal": ordinal,
        "eligible": eligible,
        "text_tokens": tokens,
        "images": images,
        "document_images": images if document_images is None else document_images,
    }


def test_inline_packing_moves_largest_whole_file_and_breaks_ties_by_ordinal():
    files = [item("large", 0, tokens=18000), item("a", 1, tokens=5000), item("b", 2, tokens=5000)]
    assert choose_inline(files, 200000, 1000) == {"a", "b"}
    assert choose_inline([item("a", 0, tokens=5000), item("b", 1, tokens=5000)], 30000, 1000) == {"b"}
    assert choose_inline([item("a", 0, tokens=6000), item("b", 1, tokens=6000)], 100000, 1000) == {"a", "b"}


def test_inline_page_images_are_all_or_on_demand_not_first_eight():
    assert choose_inline([item("ten", 0, images=10)], 200000, 1000) == set()
    assert choose_inline([item("five", 0, images=5), item("four", 1, images=4)], 200000, 1000) == {"four"}
    assert choose_inline([item("standalone", 0, images=5, document_images=0), item("eight", 1, images=8)], 200000, 1000) == {
        "standalone",
        "eight",
    }
    assert choose_inline([item("unknown", 0, eligible=False)], 200000, 1000) == set()


def test_preparation_http_retries_keep_first_start_and_run_inherits_deadline():
    init_db()
    with SessionLocal() as db:
        file, _ = make_file(db)
        user = db.get(User, file.user_id)
        send_id = str(uuid4())
        row = get_preparation(db, user, [file], "m", "first", send_id)
        deadline = start_budget(db, row)
        started = row.started_at
        repeated = get_preparation(db, user, [file], "m", "first", send_id)
        assert repeated.id == row.id and start_budget(db, repeated) == deadline
        assert repeated.started_at == started
        plan = {"preparation_id": row.id, "items": []}
        row.plan = plan
        run = Run(id=new_id("run"), user_id=user.id, prompt="first", model="m", runtime_meta={})
        db.add(run)
        db.flush()
        bind(db, run, plan)
        assert datetime.fromisoformat(run.runtime_meta["document_budget"]["deadline"]) == deadline
        row.deadline = datetime.now(UTC) - timedelta(seconds=1)
        with pytest.raises(HTTPException) as caught:
            start_budget(db, row)
        assert caught.value.status_code == 408
        assert row.started_at == started


def test_preparation_identity_binds_source_and_model_and_adopts_legacy_preflight():
    init_db()
    with SessionLocal() as db:
        file, _ = make_file(db)
        user = db.get(User, file.user_id)
        legacy = get_preparation(db, user, [file], "m", "prompt", None)
        deadline = start_budget(db, legacy)
        send_id = str(uuid4())
        adopted = get_preparation(db, user, [file], "m", "prompt", send_id)
        assert adopted.id == legacy.id and start_budget(db, adopted) == deadline
        with pytest.raises(HTTPException) as caught:
            get_preparation(db, user, [file], "changed-model", "prompt", send_id)
        assert caught.value.status_code == 409
        file.sha256 = "changed-source"
        with pytest.raises(HTTPException):
            get_preparation(db, user, [file], "m", "prompt", send_id)


def test_long_pdf_prepared_probe_becomes_on_demand_without_ocr_or_page_render():
    init_db()
    with SessionLocal() as db:
        file, index = make_file(db, total=500000)
        key = index.manifest_key
        get_storage().put_bytes(
            key,
            json.dumps(
                {
                    "parser": index.parser_version,
                    "version": 2,
                    "kind": "pdf",
                    "units": [],
                    "total_units": 500000,
                    "chars": 0,
                    "status": "partial",
                    "visual_status": "unknown",
                    "visual_units": [],
                }
            ).encode(),
        )
        file.meta = {**file.meta, "document_manifest_key": key}
        db.flush()
        plan = prepare(
            db,
            db.get(User, file.user_id),
            [file],
            ModelSpec("m", "m", capabilities=["tools", "vision"]),
            "find section",
            send_id=str(uuid4()),
        )
        assert not plan["items"][0]["inline"] and plan["items"][0]["units"] == 500000
        assert plan["items"][0]["visual"]["status"] == "unknown"
        assert db.scalar(select(OutboxMessage.id).where(OutboxMessage.payload["file_id"].as_string() == file.id).limit(1)) is None
        assert "document_budget" not in file.meta
        assert plan == prepare(
            db,
            db.get(User, file.user_id),
            [file],
            ModelSpec("m", "m", capabilities=["tools", "vision"]),
            "find section",
            send_id=db.get(DocumentPreparation, plan["preparation_id"]).send_id,
        )


def test_non_tool_model_can_inline_native_text_but_cannot_accept_partial_pdf():
    init_db()
    with SessionLocal() as db:
        file, index = make_file(db)
        key = index.manifest_key
        get_storage().put_bytes(
            key,
            json.dumps(
                {
                    "parser": index.parser_version,
                    "version": 2,
                    "kind": "pdf",
                    "units": [],
                    "total_units": 500,
                    "chars": 0,
                    "status": "partial",
                    "visual_status": "unknown",
                    "visual_units": [],
                }
            ).encode(),
        )
        file.meta = {**file.meta, "document_manifest_key": key}
        with pytest.raises(HTTPException) as caught:
            prepare(db, db.get(User, file.user_id), [file], ModelSpec("m", "m", capabilities=[]), "read", send_id=str(uuid4()))
        assert caught.value.detail["code"] == "chat_document_tools_required"
        body = b"Native text to inline"
        unit = {
            "ordinal": 0,
            "anchor": "page:1",
            "unit_number": 1,
            "name": "text.txt",
            "chars": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "byte_offset": 0,
            "byte_size": len(body),
            "quality": "native_unverified",
        }
        index.status = "ready"
        get_storage().put_bytes(key.rsplit("/", 1)[0] + "/text.txt", body)
        get_storage().put_bytes(
            key,
            json.dumps(
                {
                    "parser": index.parser_version,
                    "version": 2,
                    "kind": "pdf",
                    "units": [unit],
                    "total_units": 1,
                    "chars": len(body),
                    "status": "ready",
                    "visual_status": "none",
                    "visual_units": [],
                }
            ).encode(),
        )
        plan = prepare(db, db.get(User, file.user_id), [file], ModelSpec("m", "m", capabilities=[]), "read", send_id=str(uuid4()))
        assert plan["items"][0]["inline"]
        assert not plan["items"][0].get("visual_pages")


def test_native_preflight_jobs_join_global_lane_and_keep_original_absolute_deadline():
    from ailab_platform.api.document_operations import aware
    from ailab_platform.api.native_preparation import request_native
    from ailab_platform.models import DocumentOperation

    init_db()
    with SessionLocal() as db:
        file, _ = make_file(db)
        file.meta = {"scan": {"verdict": "clean"}}
        user = db.get(User, file.user_id)
        preparation = get_preparation(db, user, [file], "m", "read", str(uuid4()))
        deadline = start_budget(db, preparation)
        state = request_native(db, file, preparation=preparation)
        db.commit()
        operation = db.get(DocumentOperation, state["job_id"])
        assert operation.kind == "file_job" and operation.lane == "render"
        assert aware(operation.deadline) == deadline
        assert operation.binding["preparations"] == [preparation.id]
        assert not operation.binding.get("file_demand")
        again = request_native(db, file, preparation=preparation)
        assert again["job_id"] == state["job_id"]
        assert aware(operation.deadline) == deadline
        # Expired/withdrawn preparation is not a permanent file-owned demand.
        from ailab_platform.api.file_work import available

        preparation.deadline = datetime.now(UTC) - timedelta(seconds=1)
        assert not available(db, operation)


def test_file_preview_and_native_share_one_persistent_slot_and_canceling_retains_it():
    from ailab_platform.api import document_operations as operations
    from ailab_platform.api.file_work import register, start
    from ailab_platform.api.jobs import stage_job
    from ailab_platform.models import DocumentOperation

    init_db()
    with SessionLocal() as db:
        file, _ = make_file(db)
        first = stage_job(db, "preview", file_id=file.id)
        file.meta = {**file.meta, "preview_job_id": first.id, "preview": {"status": "pending", "kind": "pages"}}
        db.flush()
        registered = register(db, file, first)
        first.claim_token, first.claimed_until = "attempt", datetime.now(UTC) + timedelta(minutes=3)
        db.flush()
        claimed = start(db, file, first, "attempt")
        assert claimed.status == "running" and claimed.kind == "file_job"
        second_file, _ = make_file(db)
        job = stage_job(db, "native", file_id=second_file.id)
        second_file.meta = {**second_file.meta, "representations": {"native_text": {"status": "pending", "job_id": job.id}}}
        db.flush()
        waiting = register(db, second_file, job)
        # Execution still exists after its source is revoked; a waiting parser
        # cannot claim until cancellation is acknowledged or its lease expires.
        file.deleted_at = datetime.now(UTC)
        db.flush()
        operations.claim(db, waiting)
        assert registered.status == "canceling" and waiting.status == "pending"
        assert db.get(DocumentOperation, first.id).executor_started_at is not None
        registered.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        db.flush()
        operations.claim(db, waiting)
        assert registered.status == "failed" and waiting.status == "running"


def test_confirmed_preview_admission_rejection_releases_slot_without_renewing_deadline():
    from ailab_platform.api.document_operations import aware
    from ailab_platform.api.file_work import defer_preview, register, start
    from ailab_platform.api.jobs import stage_job

    init_db()
    with SessionLocal() as db:
        file, _ = make_file(db)
        job = stage_job(db, "preview", file_id=file.id)
        file.meta = {**file.meta, "preview_job_id": job.id, "preview": {"status": "pending", "kind": "pages"}}
        db.flush()
        register(db, file, job)
        job.claim_token, job.claimed_until = "first", datetime.now(UTC) + timedelta(minutes=3)
        db.flush()
        operation = start(db, file, job, "first")
        db.commit()
        deadline = aware(operation.execution_deadline)
        assert defer_preview(job.id, "first", db)["status"] == "pending"
        assert operation.executor_started_at is None and operation.lease_until is None
        job.claim_token = "second"
        db.flush()
        resumed = start(db, file, job, "second")
        assert resumed.status == "running" and aware(resumed.execution_deadline) == deadline


def test_inline_pdf_pages_bind_their_canonical_renders():
    from ailab_platform.models import RenderedPage

    init_db()
    with SessionLocal() as db:
        file, index = make_file(db)
        key = index.manifest_key
        body = b"Native text with one figure"
        unit = {
            "ordinal": 0,
            "anchor": "page:1",
            "unit_number": 1,
            "name": "text.txt",
            "chars": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "byte_offset": 0,
            "byte_size": len(body),
            "quality": "native_unverified",
        }
        index.status = "ready"
        get_storage().put_bytes(key.rsplit("/", 1)[0] + "/text.txt", body)
        get_storage().put_bytes(
            key,
            json.dumps(
                {
                    "parser": index.parser_version,
                    "version": 2,
                    "kind": "pdf",
                    "units": [unit],
                    "total_units": 1,
                    "chars": len(body),
                    "status": "ready",
                    "visual_status": "present",
                    "visual_units": [{"unit_number": 1}],
                }
            ).encode(),
        )
        file.meta = {**file.meta, "document_manifest_key": key}
        db.add(RenderedPage(file_id=file.id, page=1, version="poppler-1280-v1", key=f"derived/{file.id}/pages/1.png", digest="d1"))
        db.commit()
        plan = prepare(
            db, db.get(User, file.user_id), [file], ModelSpec("m", "m", capabilities=["tools", "vision"]), "read", send_id=str(uuid4())
        )
        item = plan["items"][0]
        assert item["inline"]
        assert [(page["page"], page["digest"], page["content_type"]) for page in item["visual_pages"]] == [(1, "d1", "image/png")]


def test_worker_preview_acknowledges_stopped_when_complete_returns_409_and_requires_confirmed_render_release():
    from ailab_platform.clients import ClientError
    from ailab_platform.runtime_context import attempt_id_var
    from ailab_platform.worker.preview import process_preview

    class FakePlatform:
        def __init__(self, *, render_lease=False, fail_finish=False):
            self.stopped = []
            self.finished = []
            self.render_lease = render_lease
            self.fail_finish = fail_finish

        def get_file(self, file_id, job=None):
            return {
                "id": file_id,
                "filename": "doc.docx",
                "sha256": "a" * 64,
                "status": "ready",
                "meta": {"preview_job_id": "job-1", "preview": {"status": "pending", "kind": "pages"}},
            }

        def start_file_work(self, job_id):
            return {"status": "running", "execution_deadline": None}

        def render_preview(self, file_id, job_id):
            return {
                "preview": {"status": "ready", "kind": "pages", "pages": ["p-1.png"], "page_count": 1},
                "assets": {
                    "p-1.png": {"key": f"derived/{file_id}/preview/{job_id}/p-1.png", "content_type": "image/png", "sha256": "b" * 64}
                },
                **({"render_lease_id": "lease-1", "render_generation": "gen-1"} if self.render_lease else {}),
            }

        def complete_preview(self, file_id, job_id, manifest, assets):
            raise ClientError("POST", f"/internal/files/{file_id}/preview", 409, "preview job superseded")

        def finish_render(self, lease_id, job_id, kind, generation, published):
            self.finished.append((lease_id, published))
            if self.fail_finish:
                raise RuntimeError("broker unreachable")

        def file_work_stopped(self, op_id, attempt):
            self.stopped.append((op_id, attempt))
            return {"status": "failed"}

    # Confirmed render release -> acknowledges stopped immediately
    confirmed = FakePlatform(render_lease=True, fail_finish=False)
    tok = attempt_id_var.set("attempt-ok")
    try:
        assert process_preview("fil_1", "job-1", platform=confirmed) == {"skipped": "superseded"}
    finally:
        attempt_id_var.reset(tok)
    assert confirmed.finished == [("lease-1", False)]
    assert confirmed.stopped == [("job-1", "attempt-ok")]

    # Unconfirmed render release -> does NOT acknowledge stopped (lane stays charged until expiry)
    unconfirmed = FakePlatform(render_lease=True, fail_finish=True)
    tok = attempt_id_var.set("attempt-lost")
    try:
        assert process_preview("fil_2", "job-1", platform=unconfirmed) == {"skipped": "superseded"}
    finally:
        attempt_id_var.reset(tok)
    assert unconfirmed.stopped == []


def test_execute_owned_wakes_immediately_when_command_finishes():
    import time
    from types import SimpleNamespace

    from ailab_platform.broker.documents import DocumentReader
    from ailab_platform.sandbox.base import LeaseHandle

    class FastManager:
        def exec(self, lease_id, command, timeout):
            return SimpleNamespace(exit_code=0, stdout="ok", stderr="")

    reader = DocumentReader(FastManager())
    started = time.monotonic()
    result = reader._execute_owned(LeaseHandle("l1", "ref1"), "echo ok", 30, "f1", "j1", True, preview=True, operation_id="j1")
    elapsed = time.monotonic() - started
    assert result.stdout == "ok"
    assert elapsed < 0.4, f"expected immediate wakeup, took {elapsed:.3f}s"
