"""Regression tests for Agent loop/cache/checkpoint/subtask performance optimizations."""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from ailab_platform.adapters.runtime import checkpoint_state, fresh_state
from ailab_platform.agent import background_exec as bg
from ailab_platform.agent import context_usage
from ailab_platform.agent import loop as loop_mod
from ailab_platform.agent import main as agent_main
from ailab_platform.agent.loop import AgentLoop
from ailab_platform.api.main import app
from ailab_platform.catalog import Catalog, ModelSpec
from ailab_platform.config import settings
from ailab_platform.llm import LLMResponse, ToolCall
from ailab_platform.model_policy import estimator
from ailab_platform.model_transport import ModelTransport
from ailab_platform.queue import Message
from tests.test_agent_loop import FakeBroker, FakePlatform, ScriptedLLM


def test_model_transport_reuses_http_client_within_event_loop() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": f"ok-{calls}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )

    transport = ModelTransport("http://llm.test/v1", "k", "m", transport=httpx.MockTransport(handler))

    async def two_calls():
        r1 = await transport.chat([{"role": "user", "content": "a"}], [], "m")
        c1 = transport._client
        r2 = await transport.chat([{"role": "user", "content": "b"}], [], "m")
        c2 = transport._client
        assert r1.content == "ok-1" and r2.content == "ok-2"
        assert c1 is not None and c1 is c2
        await transport.aclose()
        assert transport._client is None

    asyncio.run(two_calls())

    # A new event loop safely creates a fresh client instead of reusing a closed loop's client.
    async def second_loop():
        r3 = await transport.chat([{"role": "user", "content": "c"}], [], "m")
        assert r3.content == "ok-3"
        await transport.aclose()

    asyncio.run(second_loop())


def test_handle_message_preserves_shared_platform_and_broker() -> None:
    class SharedPlatform(FakePlatform):
        def __init__(self):
            super().__init__()
            self.closed = False

        async def job_action(self, job_id, action, **body):
            return {"state": "claimed", "token": "tok", "attempt": 1, "attempt_id": "att_1"}

        async def get_run_state(self, run_id):
            return {"status": "succeeded", "job_id": "job_1"}

        async def aclose(self):
            self.closed = True

    class SharedBroker(FakeBroker):
        def __init__(self):
            super().__init__()
            self.closed = False

        async def aclose(self):
            self.closed = True

    class FakeQueue:
        def __init__(self):
            self.acked = []

        def ack(self, topic, msg):
            self.acked.append((topic, msg.id))

    class NoopLoop(AgentLoop):
        async def process(self, run_id, attempt=1, *, attempt_id=None, checkpoint=None):
            return None

    platform, broker, queue = SharedPlatform(), SharedBroker(), FakeQueue()
    msg = Message(
        id="m1",
        payload={
            "schema_version": 1,
            "kind": "run",
            "job_id": "job_1",
            "run_id": "run_1",
            "mode": "work",
            "deadline": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "traceparent": None,
        },
        deliveries=1,
    )
    asyncio.run(agent_main.handle_message(NoopLoop(platform=platform, broker=broker), queue, msg, platform=platform, broker=broker))
    assert not platform.closed and not broker.closed and queue.acked == [(settings.run_queue, "m1")]


def test_run_skills_endpoint_and_agent_refresh_avoid_full_model_input() -> None:
    service_headers = {"X-Service-Token": settings.caller_token("agent")}
    with TestClient(app) as client:
        client.post("/v1/auth/register", json={"username": "u_skills_perf", "password": "Password123!"})
        token = client.post("/v1/auth/login", json={"username": "u_skills_perf", "password": "Password123!"}).json()["token"]
        me = {"Authorization": f"Bearer {token}"}
        client.put("/v1/skills/pptx", headers=me, json={"enabled": False})
        run = client.post("/v1/runs", headers=me, json={"prompt": "你好"}).json()
        full = client.get(f"/internal/runs/{run['id']}/model-input", headers=service_headers)
        light = client.get(f"/internal/runs/{run['id']}/skills", headers=service_headers)
        assert full.status_code == 200 and light.status_code == 200
        assert light.json()["disabled_skills"] == full.json()["disabled_skills"] == ["pptx"]
        assert light.json()["personal_skills"] == full.json()["personal_skills"]

    class CountingPlatform(FakePlatform):
        def __init__(self):
            super().__init__()
            self.full_reads = 0
            self.skill_reads = 0

        async def get_run(self, run_id):
            self.full_reads += 1
            return await super().get_run(run_id)

        async def get_run_state(self, run_id):
            return {"status": "running"}

        async def get_run_skills(self, run_id):
            self.skill_reads += 1
            return {"disabled_skills": ["pptx"], "personal_skills": []}

    platform = CountingPlatform()
    llm = ScriptedLLM(
        [
            LLMResponse(tool_calls=[ToolCall(id="c1", name="search_capabilities", arguments={"query": "ppt"})]),
            LLMResponse(tool_calls=[ToolCall(id="c2", name="load_skill", arguments={"name": "pptx"})]),
            LLMResponse(content="done"),
        ]
    )
    asyncio.run(AgentLoop(platform=platform, broker=FakeBroker(), llm=llm).process("run_1", attempt_id="att_1"))
    assert platform.full_reads == 1
    assert platform.skill_reads == 2


def test_revalidate_recall_skips_deepcopy_when_nothing_revoked() -> None:
    loop = AgentLoop(FakePlatform(), FakeBroker())
    state = {
        **fresh_state(),
        "messages": [
            {"role": "system", "content": "rules"},
            {"role": "system", "content": "context"},
            {"role": "user", "content": "hello"},
        ],
    }
    loop._states["r1"] = state
    with patch("ailab_platform.agent.context.deepcopy", side_effect=AssertionError("deepcopy should not run")) as mocked:
        asyncio.run(loop._context("r1").revalidate_recall("r1", state["messages"]))
    assert mocked.call_count == 0
    assert "validated_recall_run_ids" not in state


def test_token_estimator_ascii_fast_path_matches_regex_for_unicode() -> None:
    import re

    samples = [
        {"role": "user", "content": "Hello ASCII 123!"},
        {"role": "user", "content": "中文测试，包含全角标点与混合 English 12345"},
        {"role": "user", "content": "Emoji 🚀🎉 and Latin café naïve"},
        {
            "role": "user",
            "content": [{"type": "text", "text": "图片"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}],
        },
    ]
    for sample in samples:
        import json

        bounded = (
            sample
            if not isinstance(sample["content"], list)
            else {"role": "user", "content": [{"type": "text", "text": "图片"}, {"type": "image_url"}]}
        )
        text = json.dumps(bounded, ensure_ascii=False)
        wide = len(re.findall(r"[^\x00-\x7f]", text))
        images = 1 if isinstance(sample["content"], list) else 0
        from ailab_platform.config import settings

        expected = images * settings.vision_input_tokens + 32 + wide + (len(text) - wide + 3) // 4
        assert estimator.raw(sample) == expected


def test_single_tool_runs_admit_tool_result_once(monkeypatch) -> None:
    spec = ModelSpec("mock-fast", "Mock", provider="mock", context_tokens=32768, max_output_tokens=4096)
    monkeypatch.setattr(loop_mod, "get_catalog", lambda: Catalog([spec]))
    monkeypatch.setattr("ailab_platform.agent.context.get_catalog", lambda: Catalog([spec]))

    calls = 0
    original = loop_mod.admit_tool_result

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(loop_mod, "admit_tool_result", counting)

    class Platform(FakePlatform):
        async def get_run(self, run_id):
            return {**(await super().get_run(run_id)), "model": "mock-fast"}

    llm = ScriptedLLM([LLMResponse(tool_calls=[ToolCall(id="c1", name="ls", arguments={})]), LLMResponse(content="ok")])
    asyncio.run(AgentLoop(platform=Platform(), broker=FakeBroker(), llm=llm).process("run_1", attempt_id="att_1"))
    assert calls == 1


def test_subtasks_do_not_pollute_parent_prompt_anchors(monkeypatch) -> None:
    spec = ModelSpec("mock-fast", "Mock", provider="mock", context_tokens=32768, max_output_tokens=4096)
    monkeypatch.setattr(loop_mod, "get_catalog", lambda: Catalog([spec]))
    monkeypatch.setattr("ailab_platform.agent.context.get_catalog", lambda: Catalog([spec]))

    class SubtaskLLM:
        def __init__(self):
            self.step = 0

        async def chat_stream(self, messages, tools, model, user_id=None, on_text=None, on_reasoning=None):
            last = str(messages[-1].get("content") or "")
            if "子任务「" in last:
                return LLMResponse(content="child report", usage={"prompt_tokens": 999, "completion_tokens": 10})
            self.step += 1
            if self.step == 1:
                return LLMResponse(
                    tool_calls=[
                        ToolCall(
                            id="sub_1",
                            name="run_subtasks",
                            arguments={
                                "tasks": [
                                    {"title": "t1", "instructions": "do 1"},
                                    {"title": "t2", "instructions": "do 2"},
                                ]
                            },
                        )
                    ],
                    usage={"prompt_tokens": 120, "completion_tokens": 20},
                )
            return LLMResponse(content="all done", usage={"prompt_tokens": 250, "completion_tokens": 15})

    class Platform(FakePlatform):
        async def get_run(self, run_id):
            return {**(await super().get_run(run_id)), "model": "mock-fast", "options": {"mode": "work"}}

    platform = Platform()
    loop = AgentLoop(platform=platform, broker=FakeBroker(), llm=SubtaskLLM())
    # Bypass call_tool doc step by invoking _subtasks through a normal run with run_subtasks directly?
    # Pre-seed _deferred_tools bypass: actually offer run_subtasks directly via _tools_for_run.
    monkeypatch.setattr(loop_mod, "_tools_for_run", lambda run: loop_mod._full_catalog(run))
    asyncio.run(loop.process("run_1", attempt_id="att_1"))
    saved_anchors = platform.checkpoint["state"].get("prompt_anchors", [])
    assert saved_anchors
    assert all(anchor["tokens"] != 999 for anchor in saved_anchors)


def test_tool_catalog_fingerprint_and_image_ref_caches() -> None:
    tools = [{"type": "function", "function": {"name": "ls", "parameters": {}}}]
    state = {"context_epoch": 1, "tool_catalog_v1": tools, "tool_catalog_fingerprint": "cached-fp"}
    with patch("ailab_platform.agent.context_usage.tool_catalog_fingerprint", side_effect=AssertionError("should reuse cached fp")):
        assert context_usage.compatible(state, "m", tools)["tools"] == "cached-fp"

    raw_b64 = base64.b64encode(b"fake-jpeg-bytes").decode()
    url = f"data:image/jpeg;base64,{raw_b64}"
    img_state = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url, "detail": "high"}}]}]}
    image_files = {url: {"id": "f1", "filename": "a.jpg"}}
    refs: dict[str, dict] = {}
    first = checkpoint_state(img_state, image_files, refs)
    with patch("ailab_platform.adapters.runtime.base64.b64decode", side_effect=AssertionError("should reuse cached image ref")):
        second = checkpoint_state(img_state, image_files, refs)
    assert first["messages"] == second["messages"]


def test_background_helper_cache_and_bounded_tracker() -> None:
    src1, digest1 = bg._helper_source()
    src2, digest2 = bg._helper_source()
    assert src1 is src2 and digest1 == digest2

    class StubBroker:
        def __init__(self):
            self._background_helpers = OrderedDict(((f"lease-{i}", digest1), True) for i in range(bg.MAX_TRACKED_HELPERS + 5))

        async def put_file(self, lease_id, path, data):
            return None

        async def exec(self, lease_id, command, timeout):
            return {"exit_code": 0, "stdout": '{"ok": true, "running": false, "exit_code": 0}', "stderr": ""}

    broker = StubBroker()
    asyncio.run(bg._control(broker, "lease-new", {"action": "kill_all"}, 0))
    assert len(broker._background_helpers) == bg.MAX_TRACKED_HELPERS
    assert ("lease-new", digest1) in broker._background_helpers


def test_non_readonly_last_tool_coalesces_end_of_step_checkpoint_and_readonly_tools_parallel() -> None:
    class RecordingPlatform(FakePlatform):
        def __init__(self):
            super().__init__()
            self.checkpoint_calls = 0

        async def put_checkpoint(self, run_id, payload):
            self.checkpoint_calls += 1
            return await super().put_checkpoint(run_id, payload)

    platform = RecordingPlatform()
    llm = ScriptedLLM(
        [
            LLMResponse(tool_calls=[ToolCall(id="w1", name="write", arguments={"path": "/workspace/work/a.txt", "content": "hi"})]),
            LLMResponse(content="done"),
        ]
    )
    asyncio.run(AgentLoop(platform=platform, broker=FakeBroker(), llm=llm).process("run_1", attempt_id="att_1"))
    # Expected checkpoints:
    # 1: context build, 2: skill_init, 3: model reply (step 0), 4: write started,
    # 5: write consumed + next_step=1 coalesced, 6: model final reply, 7: final step end, 8: final workspace snapshot.
    # Without coalescing step 0 end-of-step, this would be 9.
    assert platform.checkpoint_calls == 8
    assert platform.checkpoint["state"]["next_step"] == 2

    # Concurrent read-only tools (current_time + search_library) run without pre-exec checkpoints and in parallel.
    in_flight = 0
    max_in_flight = 0

    class ParallelPlatform(FakePlatform):
        async def library(self, run_id, action, payload):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.03)
            in_flight -= 1
            return {"files": []}

    llm2 = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(id="s1", name="search_library", arguments={"query": "a"}),
                    ToolCall(id="s2", name="search_library", arguments={"query": "b"}),
                ]
            ),
            LLMResponse(content="ok"),
        ]
    )
    loop2 = AgentLoop(platform=ParallelPlatform(), broker=FakeBroker(), llm=llm2)
    with patch.object(loop_mod, "_tools_for_run", lambda run: loop_mod._full_catalog(run)):
        asyncio.run(loop2.process("run_1", attempt_id="att_1"))
    assert max_in_flight == 2


def test_is_canceled_coalesces_concurrent_polls() -> None:
    class SlowStatePlatform(FakePlatform):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def get_run_state(self, run_id):
            self.calls += 1
            await asyncio.sleep(0.03)
            return {"status": "running"}

    platform = SlowStatePlatform()
    loop = AgentLoop(platform=platform, broker=FakeBroker())

    async def scenario():
        results = await asyncio.gather(*(loop._is_canceled("run_1") for _ in range(4)))
        assert results == [False, False, False, False]
        assert platform.calls == 1
        # A subsequent poll after the first finishes still queries fresh state.
        assert await loop._is_canceled("run_1") is False
        assert platform.calls == 2

    asyncio.run(scenario())
