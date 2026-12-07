"""Library sandbox rendering reuses public lease lifecycle, including error cleanup."""

import hashlib
import io
import shutil
import tarfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document

from ailab_platform.broker.documents import DocumentReader
from ailab_platform.broker.render import LibraryRenderer
from ailab_platform.broker.service import LeaseError
from ailab_platform.sandbox.base import LeaseHandle
from tests.test_workspace_previews import _manager


def setup_renderer(tmp_path, content, filename):
    manager, api, storage = _manager(tmp_path)
    api.get_file = lambda fid, **bound: {
        "id": fid,
        "render_owner_id": "user_test",
        "status": "ready",
        "filename": filename,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "meta": {"preview_job_id": "job", "preview": {"status": "pending"}},
    }
    api.download_file = lambda fid, target, **bound: Path(target).write_bytes(content)
    api.publish_preview_page = lambda *args, **kwargs: None
    execute = manager.provider.exec

    def mock_listener(ref, command, timeout):
        if "warmup.fodt" in command or "render_sandbox_health.py baseline" in command:
            return SimpleNamespace(exit_code=0, stdout='{"tmp_used":0}')
        if "render_sandbox_health.py" in command:
            root = manager.provider.root / ref / "workspace"
            for directory in (root / "inputs", root / ".ailab"):
                for path in directory.iterdir():
                    if path.name in {"uno_convert.py", "render_sandbox_health.py", "sandbox_memory.py"}:
                        continue
                    if path.is_dir():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            return SimpleNamespace(exit_code=0, stdout="{}")
        assert "AILAB_LO_STRICT" not in command  # the mock host has no private listener to insist on
        return execute(ref, command, timeout)

    manager.provider.exec = mock_listener
    return manager, LibraryRenderer(manager), storage


def published(manager, result):
    lease_id = result["render_lease_id"]
    lease = manager.get(lease_id)
    assert manager.finish_render(
        LeaseHandle(lease_id, lease["provider_ref"]), run_id="preview:job", generation=result["render_generation"], success=True
    )


@pytest.mark.skipif(not all(shutil.which(x) for x in ["soffice", "pdftoppm", "pdfinfo", "timeout"]), reason="Office tools unavailable")
def test_docx_real_renderer_and_release(tmp_path):
    doc = Document()
    doc.add_paragraph("Library preview contract")
    data = io.BytesIO()
    doc.save(data)
    manager, renderer, storage = setup_renderer(tmp_path, data.getvalue(), "hello.docx")
    result = renderer.render("file", "job")
    assert result["preview"]["status"] == "ready" and result["preview"]["page_count"] == 1
    assert len(result["preview"]["pages"]) == 1
    key = next(iter(result["assets"].values()))["key"]
    assert storage.get_bytes(key).startswith(b"\x89PNG\r\n\x1a\n")
    published(manager, result)
    manager.release(result["render_lease_id"])
    assert manager.active_leases() == []


def test_failed_renderer_releases_and_job_id_is_bound(tmp_path):
    manager, renderer, _ = setup_renderer(tmp_path, b"broken", "bad.pdf")
    with pytest.raises(LeaseError, match="pending"):
        renderer.render("file", "wrong")
    with pytest.raises(LeaseError, match="render_failed"):
        renderer.render("file", "job")
    assert manager.active_leases() == []


@pytest.mark.skipif(not all(shutil.which(x) for x in ["node", "pdftoppm", "pdfinfo", "timeout"]), reason="reader tools unavailable")
def test_parse_reuses_same_user_sandbox_and_job_binding(tmp_path):
    source = Path(__file__).resolve().parents[2] / "vendor/office-suite/runtime/fixtures/paper.pdf"
    manager, renderer, storage = setup_renderer(tmp_path, source.read_bytes(), "paper.pdf")
    preview = renderer.render("file", "job")
    published(manager, preview)
    original = manager.platform.get_file
    manager.platform.get_file = lambda fid, **binding: {**original(fid, **binding), "size": source.stat().st_size}
    reads = []
    download = manager.platform.download_file
    manager.platform.download_file = lambda fid, target, **binding: reads.append(binding) or download(fid, target, **binding)
    parsed = DocumentReader(manager).read("file", "document-job")
    assert parsed["render_lease_id"] == preview["render_lease_id"]
    assert parsed["lease_source"] == "warm" and storage.exists(parsed["archive_key"])
    assert reads[0]["job"] == "document" and reads[0]["preview_job"] == "document-job"
    lease = manager.get(parsed["render_lease_id"])
    assert manager.finish_render(
        LeaseHandle(parsed["render_lease_id"], lease["provider_ref"]),
        run_id="document:document-job",
        generation=parsed["render_generation"],
        success=True,
    )
    manager.release(parsed["render_lease_id"])


@pytest.mark.skipif(not all(shutil.which(x) for x in ["pdftoppm", "pdfinfo", "timeout", "tar"]), reason="PDF tools unavailable")
def test_first_page_is_published_before_remaining_render(tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_blank_page(width=72, height=72)
    data = io.BytesIO()
    writer.write(data)
    manager, renderer, _ = setup_renderer(tmp_path, data.getvalue(), "pages.pdf")
    events = []
    execute = manager.exec
    manager.exec = lambda lease, cmd, timeout: (
        events.append("first" if "/first " in cmd else "second" if "/rest " in cmd else "other") or execute(lease, cmd, timeout)
    )
    manager.platform.publish_preview_page = lambda fid, job, name, count, asset: events.append(f"publish:{name}")
    result = renderer.render("file", "job")
    assert events.index("first") < events.index("publish:p-1.png") < events.index("second") < events.index("publish:p-2.png")
    assert events.count("publish:p-1.png") == 1
    published(manager, result)
    manager.release(result["render_lease_id"])


@pytest.mark.skipif(not all(shutil.which(x) for x in ["pdftoppm", "pdfinfo", "timeout", "tar"]), reason="PDF tools unavailable")
def test_waiting_page_is_rendered_before_other_remaining_pages(tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(width=72, height=72)
    data = io.BytesIO()
    writer.write(data)
    manager, renderer, _ = setup_renderer(tmp_path, data.getvalue(), "pages.pdf")
    requested, published_pages = [], []
    original = manager.platform.get_file
    manager.platform.get_file = lambda fid, **binding: {
        **original(fid, **binding),
        "meta": {**original(fid, **binding)["meta"], "preview_requested_pages": requested},
    }

    def publish(fid, job, name, count, asset):
        published_pages.append(int(name[2:-4]))
        if len(published_pages) == 1:
            requested.append(4)

    manager.platform.publish_preview_page = publish
    result = renderer.render("file", "job")
    assert published_pages == [1, 4, 2, 3]
    assert [int(name[2:-4]) for name in result["preview"]["pages"]] == [1, 2, 3, 4]
    published(manager, result)
    manager.release(result["render_lease_id"])


@pytest.mark.skipif(not all(shutil.which(x) for x in ["pdftoppm", "pdfinfo", "timeout"]), reason="PDF tools unavailable")
def test_pdf_caps_at_40_but_reports_total_page_count(tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(57):
        writer.add_blank_page(width=72, height=72)
    data = io.BytesIO()
    writer.write(data)
    manager, renderer, _ = setup_renderer(tmp_path, data.getvalue(), "57pages.pdf")
    result = renderer.render("file", "job")
    assert result["preview"]["page_count"] == 57 and len(result["preview"]["pages"]) == 40
    published(manager, result)
    manager.release(result["render_lease_id"])
    assert manager.active_leases() == []


@pytest.mark.skipif(not all(shutil.which(x) for x in ["pdftoppm", "pdfinfo", "timeout", "tar"]), reason="PDF tools unavailable")
def test_render_batches_remaining_pages_into_one_transfer(tmp_path, caplog):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=72, height=72)
    data = io.BytesIO()
    writer.write(data)
    manager, renderer, storage = setup_renderer(tmp_path, data.getvalue(), "pages.pdf")
    downloads = []
    original = manager._download

    def record_download(lease, path, local, limit):
        downloads.append(path)
        return original(lease, path, local, limit)

    manager._download = record_download
    with caplog.at_level("INFO", logger="ailab.broker.render"):
        result = renderer.render("file", "job")
    # The first page is fetched alone; every remaining page comes back in one archive.
    assert downloads == ["/workspace/.ailab/first/p-1.png", "/workspace/.ailab/rest.tar"]
    assert len(result["assets"]) == 3
    assert "convert_seconds" in caplog.text and "raster_seconds" in caplog.text
    assert all("remaining_" + phase + "_seconds" in caplog.text for phase in ("archive", "download", "extract"))
    assert all(storage.get_bytes(asset["key"]).startswith(b"\x89PNG\r\n\x1a\n") for asset in result["assets"].values())
    published(manager, result)
    manager.release(result["render_lease_id"])
    assert manager.active_leases() == []


def test_bundle_extraction_timing_excludes_time_spent_publishing(tmp_path, monkeypatch):
    from ailab_platform.broker import render

    archive = tmp_path / "source.tar"
    with tarfile.open(archive, "w") as bundle:
        for name in ("p-2.png", "p-3.png"):
            info = tarfile.TarInfo(name)
            info.size = 4
            bundle.addfile(info, io.BytesIO(b"page"))
    clock = [0.0]
    monkeypatch.setattr(render.time, "monotonic", lambda: clock[0])

    @contextmanager
    def transfer():
        import tempfile

        with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
            yield Path(directory) / "file"

    def download(lease, path, local, limit):
        clock[0] += 3
        shutil.copyfile(archive, local)

    def execute(*args):
        clock[0] += 2
        return SimpleNamespace(exit_code=0)

    manager = SimpleNamespace(transfer_file=transfer, _download=download, get=lambda handle: {})
    renderer = LibraryRenderer(manager)
    monkeypatch.setattr(renderer, "_exec", execute)
    phases = {}
    for _, local, _ in renderer._bundle(SimpleNamespace(lease_id="lease"), "/pages", ["p-2.png", "p-3.png"], 200, phases=phases):
        assert local.read_bytes() == b"page"
        clock[0] += 50
    assert phases == {"archive_seconds": 2, "download_seconds": 3, "extract_seconds": 0}


@pytest.mark.skipif(not all(shutil.which(tool) for tool in ["pdftoppm", "pdfinfo", "timeout", "tar"]), reason="PDF tools unavailable")
@pytest.mark.parametrize("failure", [None, "write", "publish"])
def test_remaining_pages_batch_capacity_before_publication_and_release_temporary_files(tmp_path, monkeypatch, caplog, failure):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(10):
        writer.add_blank_page(width=72, height=72)
    content = io.BytesIO()
    writer.write(content)
    manager, renderer, storage = setup_renderer(tmp_path, content.getvalue(), "pages.pdf")
    batches = []
    reserve = manager.platform.reserve_derived_batch
    temporary = []
    transfer = manager.transfer_file

    def reserve_batch(items):
        batches.append(len(items))
        return reserve(items)

    def checked_publish(file_id, job_id, name, count, asset):
        assert manager.platform.assets[asset["key"]]["state"] == "staged"
        assert storage.get_bytes(asset["key"]).startswith(b"\x89PNG\r\n\x1a\n")
        if failure == "publish" and int(name[2:-4]) == 3:
            raise OSError("publication failed")
        manager.platform.assets[asset["key"]]["state"] = "ready"

    put_file = storage.put_file

    def checked_write(key, path, content_type):
        if failure == "write" and int(Path(key).name[2:-4]) == 3:
            raise OSError("write failed")
        return put_file(key, path, content_type)

    def abandon_writer(job_id):
        return {"deletable": [grant for grant in manager.platform.assets.values() if grant["state"] != "ready"]}

    from contextlib import contextmanager

    @contextmanager
    def recorded_transfer():
        with transfer() as local:
            temporary.append(local)
            yield local

    monkeypatch.setattr(manager.platform, "reserve_derived_batch", reserve_batch)
    monkeypatch.setattr(manager.platform, "publish_preview_page", checked_publish)
    monkeypatch.setattr(manager.platform, "abandon_derived_writer", abandon_writer, raising=False)
    monkeypatch.setattr(manager, "transfer_file", recorded_transfer)
    monkeypatch.setattr(storage, "put_file", checked_write)
    with caplog.at_level("INFO", logger="ailab.broker.render"):
        if failure:
            with pytest.raises(OSError, match=f"{'publication' if failure == 'publish' else 'write'} failed"):
                renderer.render("file", "job")
        else:
            result = renderer.render("file", "job")
    assert all(not path.exists() for path in temporary)
    if failure:
        assert batches == [8]
        assert manager.active_leases() == []
        assert all(grant["state"] == "ready" and storage.exists(key) for key, grant in manager.platform.assets.items())
        assert len(storage.list_prefix("derived/").items) == (2 if failure == "publish" else 1)
        return
    assert batches == [8, 1]
    assert len(result["assets"]) == 10
    assert "remaining_raster_seconds" in caplog.text and "remaining_write_seconds" in caplog.text
    published(manager, result)
    manager.release(result["render_lease_id"])


@pytest.mark.skipif(not all(shutil.which(x) for x in ["pdftoppm", "pdfinfo", "timeout", "tar"]), reason="PDF tools unavailable")
def test_render_rejects_unexpected_archive_members(tmp_path):
    manager, renderer, _ = setup_renderer(tmp_path, b"a,b\n1,2\n", "sheet.csv")
    original = manager._download

    def tamper(lease, path, local, limit):
        original(lease, path, local, limit)
        with tarfile.open(local, "a") as bundle:
            entry = tarfile.TarInfo("../escape")
            entry.size = 1
            bundle.addfile(entry, io.BytesIO(b"x"))

    manager._download = tamper
    with pytest.raises(LeaseError, match="invalid_render_output"):
        renderer.render("file", "job")
    assert manager.active_leases() == []


@pytest.mark.skipif(
    not all(shutil.which(x) for x in ["soffice", "pdftoppm", "pdfinfo", "timeout", "tar"]), reason="Office tools unavailable"
)
def test_visual_page_requests_reuse_private_pdf_and_keep_requested_order(tmp_path):
    document = Document()
    document.add_paragraph("First")
    document.add_page_break()
    document.add_paragraph("Second")
    data = io.BytesIO()
    document.save(data)
    content = data.getvalue()
    manager, renderer, storage = setup_renderer(tmp_path, content, "hello.docx")
    original = manager.platform.get_file
    manager.platform.get_file = lambda fid, **bound: {
        **original(fid, **bound),
        "sha256": hashlib.sha256(content).hexdigest(),
        "meta": {"preview_job_id": "job", "preview": {"status": "pending"}, "ocr_render_job_id": "job", "ocr_render_pages": [2, 1]},
    }
    commands = []
    execute = manager.exec
    manager.exec = lambda lease, cmd, timeout: commands.append(cmd) or execute(lease, cmd, timeout)
    first = renderer.render("file", "job")
    published(manager, first)
    second = renderer.render("file", "job")
    published(manager, second)
    other = renderer.render("other-file", "job")
    published(manager, other)
    assert [int(name[2:-4]) for name in first["preview"]["pages"]] == [2, 1]
    assert second["preview"] == first["preview"]
    assert [first["assets"][name]["sha256"] for name in first["preview"]["pages"]] == [
        second["assets"][name]["sha256"] for name in second["preview"]["pages"]
    ]
    assert [first["assets"][name]["sha256"] for name in first["preview"]["pages"]] == [
        other["assets"][name]["sha256"] for name in other["preview"]["pages"]
    ]
    render_commands = [cmd for cmd in commands if "render_preview.py" in cmd]
    assert other["preview"] == first["preview"]
    assert len(render_commands) == 6
    assert "/workspace/inputs/input.docx" in render_commands[0]
    assert "/workspace/inputs/cached.pdf" in render_commands[2]
    assert "/workspace/inputs/input.docx" in render_commands[4]
    assert storage.list_prefix("derived/file/render-cache/")


def test_render_uses_the_reserved_render_class_and_reads_bound_to_its_job(tmp_path):
    """A render is a system lease of the render profile; every file read names the preview job."""
    manager, renderer, _ = setup_renderer(tmp_path, b"broken", "bad.pdf")
    reads, acquired = [], []
    original_get = manager.platform.download_file
    manager.platform.download_file = lambda fid, target, **bound: reads.append(bound) or original_get(fid, target, **bound)
    original_acquire = manager.acquire
    manager.acquire = lambda spec, principal, **kw: acquired.append((spec, principal)) or original_acquire(spec, principal, **kw)
    with pytest.raises(LeaseError, match="render_failed"):
        renderer.render("file", "job")
    spec, principal = acquired[0]
    assert spec.profile == "render" and principal.system and spec.max_lifetime <= 120
    assert reads and all(r.get("job") == "preview" and r.get("preview_job") == "job" for r in reads)
    assert manager.active_leases() == []


@pytest.mark.skipif(not all(shutil.which(x) for x in ["soffice", "pdftoppm", "pdfinfo", "timeout"]), reason="Office tools unavailable")
@pytest.mark.parametrize("potx", [False, True])
def test_template_real_sandbox_preview_includes_cached_first_page_thumbnail(tmp_path, potx):
    from PIL import Image

    from tests.test_templates import pptx

    filename = "template.potx" if potx else "template.pptx"
    manager, renderer, storage = setup_renderer(tmp_path, pptx(slides=2, potx=potx), filename)
    original = manager.platform.get_file
    manager.platform.get_file = lambda fid, **bound: {
        **original(fid, **bound),
        "meta": {"template_kind": "pptx", "preview_job_id": "job", "preview": {"status": "pending", "kind": "pages"}},
    }
    result = renderer.render("file", "job")
    assert len(result["preview"]["pages"]) == 2
    assert set(result["assets"]) == {*result["preview"]["pages"], "template-thumbnail.jpg"}
    asset = result["assets"]["template-thumbnail.jpg"]
    assert asset["key"] == "derived/file/preview/job/template-thumbnail.jpg"
    with Image.open(io.BytesIO(storage.get_bytes(asset["key"]))) as image:
        assert image.format == "JPEG" and image.width == 480
    published(manager, result)
    manager.release(result["render_lease_id"])
    assert manager.active_leases() == []


@pytest.mark.skipif(
    not all(shutil.which(x) for x in ["soffice", "pdftoppm", "pdfinfo", "timeout", "tar"]), reason="Office tools unavailable"
)
def test_workbook_render_reports_where_each_printed_sheet_starts(tmp_path):
    from openpyxl import Workbook

    book = Workbook()
    book.active.title = "Alpha"
    for row in range(1, 120):
        book.active.append([f"alpha {row}", row])
    book.create_sheet("Empty")
    hidden = book.create_sheet("Hidden")
    hidden["A1"], hidden.sheet_state = "hidden", "hidden"
    book.create_sheet("Gamma")["A1"] = "gamma"
    data = io.BytesIO()
    book.save(data)
    content = data.getvalue()
    manager, renderer, _ = setup_renderer(tmp_path, content, "book.xlsx")
    original = manager.platform.get_file
    manager.platform.get_file = lambda fid, **bound: {
        **original(fid, **bound),
        "meta": {"preview_job_id": "job", "preview": {"status": "pending"}, "ocr_render_job_id": "job", "ocr_render_pages": [1]},
    }
    outlines = []
    manager.platform.publish_preview_page = lambda fid, job, name, count, asset, **extra: outlines.append((name, count, extra))
    # The second render converts nothing: the cached PDF keeps the outline.
    for _ in range(2):
        result = renderer.render("file", "job")
        published(manager, result)
    (name, count, extra), cached = outlines
    assert name == "p-1.png" and cached == outlines[0]
    assert extra["sheet_pages"] == [{"sheet": "Alpha", "first_page": 1}, {"sheet": "Gamma", "first_page": count}]
    assert count > 2  # Alpha spans several pages; Empty and Hidden print none


def test_deleted_source_during_export_acknowledges_stopped_and_releases_lease(tmp_path):
    """When the source file is deleted mid-export (409), the broker releases the sandbox and stops file_work."""
    from datetime import UTC, datetime, timedelta

    from ailab_platform.clients import ClientError
    from ailab_platform.runtime_context import attempt_id_var

    manager, renderer, _ = setup_renderer(tmp_path, b"%PDF-1.4\n", "report.pdf")
    deadline = (datetime.now(UTC) + timedelta(minutes=2)).isoformat()
    original_get = manager.platform.get_file
    manager.platform.get_file = lambda fid, **bound: {
        **original_get(fid, **bound),
        "meta": {
            "preview_job_id": "job",
            "preview": {"status": "pending", "kind": "pages"},
            "preview_execution": {"operation_id": "job", "deadline": deadline},
        },
    }
    stopped = []
    manager.platform.file_work_stopped = lambda op, attempt: stopped.append((op, attempt)) or {"status": "failed"}
    manager.platform.file_work_owned = lambda op: {"owned": True}
    manager.platform.abandon_derived_writer = lambda job_id: {"deletable": []}
    manager.platform.reserve_derived = lambda **kw: (_ for _ in ()).throw(
        ClientError("POST", "/internal/derived-assets/reserve", 409, "source_unavailable")
    )
    # Minimal fake PDF page output so _exec succeeds and export hits reserve_derived -> 409.
    original_exec = manager.exec

    def fake_exec(lease_id, command, timeout=60):
        if "render_preview.py" in command:
            import json

            first_dir = manager.provider.root / manager.store.get(lease_id)["provider_ref"] / "workspace/.ailab/first"
            first_dir.mkdir(parents=True, exist_ok=True)
            (first_dir / "p-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            return SimpleNamespace(exit_code=0, stdout=json.dumps({"kind": "pages", "pages": ["p-1.png"], "page_count": 1}), stderr="")
        return original_exec(lease_id, command, timeout)

    manager.exec = fake_exec
    token = attempt_id_var.set("attempt-1")
    try:
        with pytest.raises(ClientError) as exc:
            renderer.render("file", "job")
        assert exc.value.status == 409
    finally:
        attempt_id_var.reset(token)
    assert manager.active_leases() == []
    assert stopped == [("job", "attempt-1")]


def test_normal_render_failure_does_not_call_file_work_stopped(tmp_path):
    """A non-cancellation render failure lets complete_preview record the real failure reason."""
    from datetime import UTC, datetime, timedelta

    from ailab_platform.runtime_context import attempt_id_var

    manager, renderer, _ = setup_renderer(tmp_path, b"broken", "bad.pdf")
    deadline = (datetime.now(UTC) + timedelta(minutes=2)).isoformat()
    original_get = manager.platform.get_file
    manager.platform.get_file = lambda fid, **bound: {
        **original_get(fid, **bound),
        "meta": {
            "preview_job_id": "job",
            "preview": {"status": "pending", "kind": "pages"},
            "preview_execution": {"operation_id": "job", "deadline": deadline},
        },
    }
    stopped = []
    manager.platform.file_work_stopped = lambda op, attempt: stopped.append((op, attempt)) or {"status": "failed"}
    manager.platform.file_work_owned = lambda op: {"owned": True}
    token = attempt_id_var.set("attempt-2")
    try:
        with pytest.raises(LeaseError, match="render_failed"):
            renderer.render("file", "job")
    finally:
        attempt_id_var.reset(token)
    assert manager.active_leases() == []
    assert stopped == []


def test_interactive_render_downloads_pdf_once_reuses_manifest_page_text_and_publishes_pdf_early(tmp_path):
    """Interactive previews avoid a second pdftotext exec, download document.pdf once, and publish it with page 1."""
    import json

    manager, renderer, _ = setup_renderer(tmp_path, b"fake-docx", "deck.docx")
    downloads = []
    original_download = manager._download

    def tracked_download(lease, path, local, limit):
        downloads.append(path)
        return original_download(lease, path, local, limit)

    manager._download = tracked_download
    published_calls = []
    manager.platform.publish_preview_page = lambda fid, job, name, count, asset, **extra: published_calls.append((name, count, extra))
    commands = []

    def fake_exec(lease_id, command, timeout=60):
        commands.append(command)
        root = manager.provider.root / manager.store.get(lease_id)["provider_ref"] / "workspace"
        if "/workspace/.ailab/first" in command:
            first_dir = root / ".ailab/first"
            first_dir.mkdir(parents=True, exist_ok=True)
            (first_dir / "p-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (first_dir / "document.pdf").write_bytes(b"%PDF-1.4\n%fake")
            return SimpleNamespace(
                exit_code=0,
                stdout=json.dumps(
                    {
                        "kind": "pages",
                        "pages": ["p-1.png"],
                        "page_count": 1,
                        "pdf_cache": "document.pdf",
                        "pages_text": ["Revenue Q4"],
                    }
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected extra exec: {command}")

    manager.exec = fake_exec
    result = renderer.render("file", "job")
    published(manager, result)

    # No separate pdftotext exec was spawned.
    assert not any("pdftotext" in cmd for cmd in commands)
    # document.pdf was downloaded from the sandbox exactly once, not twice.
    assert downloads.count("/workspace/.ailab/first/document.pdf") == 1
    # Page 1 publication already carries pdf_asset and pages_text for immediate PDF.js opening.
    assert len(published_calls) == 1
    name, count, extra = published_calls[0]
    assert name == "p-1.png" and count == 1
    assert extra["pdf_asset"]["key"] == "derived/file/preview/job/document.pdf"
    assert extra["pages_text"] == ["Revenue Q4"]
    assert result["preview"]["pdf"] == "document.pdf"
    assert result["preview"]["pages_text"] == ["Revenue Q4"]
