from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from antares_agent.config import Settings
from antares_agent.runtime import Runtime, prepare_home


async def test_forced_policy(tmp_path):
    settings = Settings(workspace=tmp_path, codex_home=tmp_path / "codex")
    runtime = Runtime(settings)
    assert runtime.handle_request("item/commandExecution/requestApproval", {}) == {
        "decision": "decline"
    }
    assert runtime.handle_request("item/fileChange/requestApproval", {}) == {"decision": "decline"}
    calls = []

    class Client:
        def thread_resume(self, session, options):
            return SimpleNamespace(
                thread=SimpleNamespace(id=session),
                model="previous-model",
                approvals_reviewer=SimpleNamespace(value="auto_review"),
            )

        def turn_start(self, session, inputs, options):
            calls.append(options)
            return SimpleNamespace(turn=SimpleNamespace(id="turn"))

    runtime.client = Client()
    session, model = await runtime.prepare("thread", "fixture-model", "auto", "")
    assert (session, model) == ("thread", "fixture-model")
    runtime.models = AsyncMock(
        return_value=[
            {
                "id": "fixture-model",
                "default_effort": "medium",
                "supported_efforts": ["medium", "ultra"],
            }
        ]
    )
    for mode, effort in (("plan", None), ("auto", "ultra")):
        context = "MAILCTL_SESSION=/mail/test" if mode == "auto" else None
        await runtime.turn("thread", "hello", mode, effort, "fixture-model", mail_context=context)
    assert all(
        c["approvalsReviewer"] == "auto_review" and c["approvalPolicy"] == "on-request"
        for c in calls
    )
    assert calls[0]["sandboxPolicy"]["type"] == "readOnly"
    assert "additionalContext" not in calls[0]
    assert calls[1]["additionalContext"]["mail"]["value"] == "MAILCTL_SESSION=/mail/test"
    assert calls[0]["collaborationMode"]["mode"] == "plan"
    assert calls[1]["sandboxPolicy"]["networkAccess"]
    assert calls[1]["model"] == "fixture-model"
    assert calls[0]["collaborationMode"]["settings"]["reasoning_effort"] == "medium"
    assert calls[1]["collaborationMode"]["settings"]["reasoning_effort"] == "ultra"
    assert all(c["collaborationMode"]["settings"]["developer_instructions"] is None for c in calls)
    assert calls[1]["sandboxPolicy"]["writableRoots"] == [
        str(tmp_path),
        str(tmp_path / ".agents/skills"),
    ]


async def test_model_catalog(tmp_path):
    runtime = Runtime(Settings(workspace=tmp_path))
    calls = []

    class Client:
        def request(self, method, params, response_model):
            calls.append(params)
            return SimpleNamespace(
                data=[
                    SimpleNamespace(
                        model="model-b" if params["cursor"] else "model-a",
                        display_name="Model",
                        is_default=not params["cursor"],
                        hidden=False,
                        default_reasoning_effort=SimpleNamespace(value="medium"),
                        supported_reasoning_efforts=[
                            SimpleNamespace(reasoning_effort=SimpleNamespace(value="medium"))
                        ],
                    ),
                    SimpleNamespace(hidden=True),
                ],
                next_cursor=None if params["cursor"] else "page-2",
            )

    runtime.client = Client()
    assert [m["id"] for m in await runtime.models()] == ["model-a", "model-b"]
    assert calls == [
        {"includeHidden": False, "cursor": None},
        {"includeHidden": False, "cursor": "page-2"},
    ]


def test_resource_layout(tmp_path):
    settings = Settings(codex_home=tmp_path / "private", resources_dir=tmp_path / "resources")
    skill = settings.codex_home / "skills/example/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("skill")
    prepare_home(settings)
    prepare_home(settings)
    assert (settings.codex_home / "skills").is_symlink()
    assert (settings.resources_dir / "skills/example/SKILL.md").read_text() == "skill"
    (settings.codex_home / "skills").unlink()
    (settings.codex_home / "skills").mkdir()
    with pytest.raises(ValueError, match="冲突"):
        prepare_home(settings)


async def test_delete_errors(tmp_path):
    from unittest.mock import Mock

    from openai_codex.errors import InvalidRequestError

    runtime = Runtime(Settings(workspace=tmp_path))
    runtime.client = SimpleNamespace(
        request=Mock(side_effect=InvalidRequestError(-32600, "permission denied"))
    )
    with pytest.raises(InvalidRequestError):
        await runtime.delete_thread("session")
    runtime.client.request.side_effect = InvalidRequestError(
        -32600, "no rollout found for thread id session"
    )
    await runtime.delete_thread("session")
