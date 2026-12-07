"""Self-developed runtime state, independent of model and orchestration frameworks."""

import base64
import hashlib
from copy import deepcopy

from ..contracts.model_context import CONTEXT_ABI_VERSION

RUNTIME_VERSION = 1
NON_REPLAYABLE = frozenset({"bash"})
UNCERTAIN_EXEC = "此命令在中断前可能已部分执行，未重跑；请先检查工作区。"


def fresh_state():
    return {
        "runtime_version": RUNTIME_VERSION,
        "context_abi_version": CONTEXT_ABI_VERSION,
        "context_epoch": 0,
        "messages": [],
        "next_step": 0,
        "pending": [],
        "tool_log": {},
        "plan": [],
        "artifacts": [],
        "sources": [],
        "delivered": {},
        "workspace": None,
        "workspace_dirty": False,  # file tools ran since the last saved snapshot
        "final_summary": "",
        "finished": False,
    }


def restored_state(checkpoint):
    state = deepcopy(checkpoint["state"])
    if state.get("runtime_version") != RUNTIME_VERSION:
        raise ValueError("unsupported runtime checkpoint")
    state.setdefault("sources", [])  # checkpoints written before sources were persisted
    return state


def checkpoint_state(state, image_files, image_refs=None):
    """Persist authorized immutable file references instead of copying base64 images at every step."""

    def image_reference(part):
        url = part["image_url"]["url"]
        detail = part["image_url"].get("detail")
        file_meta = image_files[url]
        cached = image_refs.get(url) if image_refs is not None else None
        if cached is not None and cached.get("file") == file_meta and cached.get("detail") == detail:
            return cached
        header, data = url.split(",", 1)
        digest = hashlib.sha256(base64.b64decode(data, validate=True)).hexdigest()
        ref = {
            "type": "ailab_image",
            "file": file_meta,
            "sha256": digest,
            "header": header,
            "detail": detail,
        }
        if image_refs is not None:
            image_refs[url] = ref
        return ref

    messages = []
    for message in state["messages"]:
        content = message.get("content")
        if isinstance(content, list):
            content = [
                image_reference(part) if part.get("type") == "image_url" and part.get("image_url", {}).get("url") in image_files else part
                for part in content
            ]
            message = {**message, "content": content}
        messages.append(message)
    pending = []
    for parts in state.get("pending_image_inputs", []):
        pending.append([image_reference(p) if p.get("type") == "image_url" and p["image_url"]["url"] in image_files else p for p in parts])
    return {**state, "messages": messages, **({"pending_image_inputs": pending} if pending else {})}
