"""Exercise both application graphs and native SDKs against an offline HTTP transport."""
from collections import defaultdict
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.domain.resources import ModelProtocol
from mcp_support import build_client, create_plan, start_run, wait_for_run
from model_http_support import responses_tool_reply


@pytest.mark.parametrize("protocol", ["responses", "messages"])
def test_planning_and_execution_replay_native_reasoning_and_export_only_visible_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: ModelProtocol,
) -> None:
    requests: dict[str, list[dict[str, Any]]] = defaultdict(list)
    first_calls = {"planner": "list_resources", "executor": "fixture_inspect"}
    vendor_options = {"custom_setting": {"values": [False, None, 1]}}
    options = ({"reasoning": {"summary": "auto"}, "store": False} if protocol == "responses"
               else {"thinking": {"type": "adaptive"}})
    reason_text = "查看观察\n<原文>"
    opaque = "opaque-protocol-data"
    task = {"task_no": 1, "type": "judge", "title": "检查", "goal": "观察", "success_criteria": ["可见"]}

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        stage = payload["model"]
        requests[stage].append(payload)
        turn = len(requests[stage])
        call_id = f"{stage}-{turn}"
        if turn == 1:
            name, arguments = first_calls[stage], {}
        elif stage == "planner":
            name, arguments = "finish_plan", {"title": "检查", "setup_steps": [], "assumptions": [], "tasks": [task]}
        else:
            name, arguments = "finish_task", {"status": "passed", "summary": "观察结果符合标准"}
        if protocol == "responses":
            assert request.url.path == "/v1/responses"
            reasoning = {"type": "reasoning", "id": f"rs_{call_id}", "encrypted_content": opaque,
                         "summary": [{"type": "summary_text", "text": "摘要"}]}
            if turn == 1:
                reasoning["content"] = [{"type": "reasoning_text", "text": reason_text}]
            return responses_tool_reply(stage, name, call_id, json.dumps(arguments), reasoning=reasoning)
        assert request.url.path == "/anthropic/v1/messages"
        return httpx.Response(200, json={
            "id": f"msg_{call_id}", "type": "message", "role": "assistant", "model": stage,
            "content": [{"type": "thinking", "thinking": reason_text if turn == 1 else "", "signature": opaque},
                        {"type": "tool_use", "id": call_id, "name": name, "input": arguments}],
            "stop_reason": "tool_use", "usage": {"input_tokens": 30, "output_tokens": 8},
        })

    with monkeypatch.context() as model_network:
        transport = httpx.MockTransport(respond)
        model_network.setattr(httpx.AsyncHTTPTransport, "handle_async_request",
                              lambda self, request: transport.handle_async_request(request))
        with build_client(tmp_path) as client:
            settings = client.get("/api/settings").json()
            draft = settings["settings"]
            profile = draft["llm"]["profiles"][0]
            profile.pop("api_key_configured")
            profiles = [{**profile, "id": stage, "mode": "real", "model": stage, "protocol": protocol,
                         "base_url": "https://model.invalid/" + ("v1" if protocol == "responses" else "anthropic"),
                         "api_key": "offline", "request_parameters": {**options, **vendor_options} if stage == "executor" else {}}
                        for stage in first_calls]
            draft["llm"].update(profiles=profiles, planning_model_id="planner", execution_model_id="executor")
            saved = client.put("/api/settings", json={"version": settings["version"], "settings": draft})
            assert saved.status_code == 200, saved.text
            plan = create_plan(client)
            run_id = start_run(client, plan)
            detail = wait_for_run(client, run_id)
            report = client.get(f"/api/runs/{run_id}").json()
            assert detail["run"]["verdict"] == "PASS", report["events"]
            ai_messages = [entry["event"]["message"] for entry in report["events"]
                           if entry["event"]["type"] == "message.appended" and entry["event"]["message"]["role"] == "ai"]
            assert ai_messages[0]["content"] == [{"type": "reasoning_text", "text": reason_text}]
            assert ai_messages[0]["tool_calls"][0]["id"] == "executor-1"
            assert ai_messages[1]["content"] == ([{"type": "reasoning_summary", "text": "摘要"}] if protocol == "responses" else [])
            assert opaque not in json.dumps(report)
            for export_format in ("json", "html"):
                export = client.post(f"/api/runs/{run_id}/exports", json={"format": export_format})
                assert export.status_code == 201
                artifact = client.get(f"/api/artifacts/{export.json()['id']}")
                assert opaque not in artifact.text
                if export_format == "json":
                    assert artifact.json()["events"] == report["events"]
                else:
                    assert '<summary>思考内容</summary>' in artifact.text and '&lt;原文&gt;' in artifact.text
                    assert ('<summary>思考摘要</summary>' in artifact.text) == (protocol == "responses")

    for stage, turns in requests.items():
        assert len(turns) == 2
        for payload in turns:
            assert "previous_response_id" not in payload
            if stage == "executor":
                assert all(payload[key] == value for key, value in {**options, **vendor_options}.items())
            else:
                assert not {"reasoning", "thinking", "temperature", "store", "custom_setting"}.intersection(payload)
        if protocol == "responses":
            items = turns[1]["input"]
            thought, call, result = items[-3:]
            assert thought["type"] == "reasoning" and thought["content"][0]["text"] == reason_text
            assert thought["encrypted_content"] == opaque
            assert call["type"] == "function_call" and result["type"] == "function_call_output"
            assert call["call_id"] == result["call_id"] == f"{stage}-1"
            if stage == "executor":
                assert any(block["type"] == "input_image" for block in result["output"])
        else:
            assistant, user = turns[1]["messages"][-2:]
            thought, call = assistant["content"]
            assert thought == {"type": "thinking", "thinking": reason_text, "signature": opaque}
            result = user["content"][0]
            assert call["type"] == "tool_use" and result["type"] == "tool_result"
            assert call["id"] == result["tool_use_id"] == f"{stage}-1"
            if stage == "executor":
                assert any(block["type"] == "image" for block in result["content"])
