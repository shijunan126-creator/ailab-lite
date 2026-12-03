"""Proxy bounded workspace data after API ownership authorization."""

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..config import settings
from ..deps import current_user, get_db
from ..models import User
from .routes_files import _ClosingStreamingResponse
from .routes_runs import _get_owned_run

router = APIRouter()


class WorkspaceStream:
    def __init__(self, response, client):
        self.response, self.client = response, client
        self.chunks = response.iter_bytes(65536)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.chunks)

    def close(self):
        self.response.close()
        self.client.close()


def request_workspace(db, user, run_id, path, operation, selections=None, version=None):
    run = _get_owned_run(db, run_id, user)
    if run.conversation_id:
        from .routes_conversations import _owned

        _owned(db, run.conversation_id, user)
    if run.status != "running":
        raise HTTPException(410, "live workspace unavailable")
    client = httpx.Client(timeout=httpx.Timeout(90, connect=3), trust_env=False)
    response = None
    try:
        request = client.build_request(
            "POST",
            f"{settings.broker_base_url}/internal/runs/{run.id}/workspace/{operation}",
            headers={"X-Service-Token": settings.caller_token("api")},
            json={
                "user_id": user.id,
                "path": path,
                **({"selections": selections} if selections else {}),
                **({"version": version} if version else {}),
            },
        )
        response = client.send(request, stream=True)
        if response.status_code != 200:
            raise HTTPException(response.status_code, "workspace unavailable")
        if operation != "content":
            response.read()
            return response.json()

        db.close()
        return _ClosingStreamingResponse(
            WorkspaceStream(response, client),
            media_type="application/octet-stream",
            headers={"Cache-Control": "private, no-store", "ETag": response.headers.get("ETag", "")},
        )
    except BaseException:
        if response is not None:
            response.close()
        client.close()
        raise
    finally:
        if operation != "content":
            if response is not None:
                response.close()
            client.close()


@router.get("/v1/runs/{run_id}/workspace/document")
def document(
    run_id: str,
    path: str = Query(min_length=1, max_length=1000),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
    structure: bool = False,
):
    return request_workspace(db, user, run_id, path, "document" if structure else "open")


@router.get("/v1/runs/{run_id}/workspace/content")
def content(
    run_id: str, path: str = Query(min_length=1, max_length=1000), user: User = Depends(current_user), db: Session = Depends(get_db)
):
    return request_workspace(db, user, run_id, path, "content")


@router.get("/v1/runs/{run_id}/workspace/preview")
def preview(
    run_id: str, path: str = Query(min_length=1, max_length=1000), user: User = Depends(current_user), db: Session = Depends(get_db)
):
    manifest = request_workspace(db, user, run_id, path, "preview")
    if manifest.get("error"):
        raise HTTPException(422, "预览生成失败")
    return manifest


def printed_workspace_page(db, user, ref):
    """The text of the printed page a citation names, when the run has a rendered document.

    Word and Excel have no page a workspace index could check, so the page comes from the render the
    browser selected in - the same rule a library citation follows. None leaves the locator to the index.
    """
    number = ref.at[len("page:") :] if ref.at.startswith("page:") else ""
    if not number.isdigit():
        return None
    try:
        manifest = request_workspace(db, user, ref.run_id, ref.path, "preview", version=ref.version)
    except HTTPException:
        return None  # no render to consult: the index still gets its chance
    if manifest.get("kind") != "pages" or not manifest.get("pdf"):
        return None
    texts = manifest.get("pages_text") or []
    page = int(number)
    total = manifest.get("page_count") or len(manifest.get("pages") or [])
    if page < 1 or (isinstance(total, int) and page > total):
        raise HTTPException(422, "document_page_out_of_range")
    # A render made before page text was captured still proves the page exists; only the quote
    # cannot be checked then, which an empty string says.
    return texts[page - 1] if page <= len(texts) else ""


def workspace_reference(db, user, ref):
    printed = printed_workspace_page(db, user, ref)
    if printed is not None:
        return ref.path.rsplit("/", 1)[-1], printed
    index = request_workspace(db, user, ref.run_id, ref.path, "check", [ref.at], ref.version)
    if index.get("version") != ref.version:
        raise HTTPException(409, "workspace version changed")
    selections = index.get("selections") or []
    if len(selections) != 1:
        raise HTTPException(422, "workspace locator unavailable")
    return ref.path.rsplit("/", 1)[-1], selections[0]["text"]
