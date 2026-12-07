"""Actual chat-turn registry/loop with an in-memory DB and a scripted model.

No TestClient lifespan, migrations, embeddings, or external model calls. These
tests prove tool wiring and delivery, not natural-language quality of a live LLM.
"""

import asyncio
import json
from copy import deepcopy
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.chat.client import ModelChunk
from app.chat.turns import ChatTurnRegistry, build_turn_registry
from app.db import Base
from app.models import ChatSession, Message, User

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "simulation" / "fleet.json"


@pytest.fixture
def simulation_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        user = User(
            email="simulation@test.invalid", display_name="Simulation", password_hash="unused"
        )
        db.add(user)
        db.flush()
        session = ChatSession(user_id=user.id, title="New Chat")
        db.add(session)
        db.commit()
        identifiers = session.id, user.id
    yield factory, *identifiers
    engine.dispose()


def test_simulation_tool_registered_without_removing_existing_tools():
    names = [schema["function"]["name"] for schema in build_turn_registry().schemas()]
    assert set(names) == {
        "search_knowledge_base",
        "execute_code",
        "create_artifact",
        "run_simulation",
        "clarify_simulation",
        "resolve_simulation_clarification",
    }
    assert len(names) == len(set(names))


@pytest.mark.parametrize("kind", ["success", "invalid_input", "division_by_zero"])
def test_turn_delivers_simulation_result_to_model_and_persists_answer(simulation_session, kind):
    factory, session_id, user_id = simulation_session
    definition = json.loads(EXAMPLE.read_text("utf-8"))
    if kind == "invalid_input":
        del definition["parameters"][0]["origin"]
    elif kind == "division_by_zero":
        definition["outputs"][0]["expression"] = "fleet / 0"

    class ScriptedModel:
        def __init__(self):
            self.calls = []
            self.tool_response = None
            self.answer = None

        async def stream(self, messages, tools):
            self.calls.append(deepcopy(messages))
            if len(self.calls) == 1:
                assert "run_simulation" in [tool["function"]["name"] for tool in tools]
                yield ModelChunk(
                    type="tool_call",
                    id="simulation-call",
                    name="run_simulation",
                    arguments=definition,
                )
            else:
                tool_message = messages[-1]
                assert tool_message["role"] == "tool"
                assert tool_message["tool_call_id"] == "simulation-call"
                self.tool_response = json.loads(tool_message["content"])
                if kind == "success":
                    comparison = self.tool_response["result"]["scenarios"][0]["outputs"]["total"]
                    self.answer = f"Kapasitas skenario: {comparison['scenarioValue']} ton/hari."
                else:
                    self.answer = "Simulasi belum berhasil; input perlu diperbaiki."
                yield ModelChunk(type="text", text=self.answer)

    model = ScriptedModel()

    async def execute():
        registry = ChatTurnRegistry(
            model=model,
            client=None,
            embedder=None,
            session_factory=factory,
            max_concurrent=1,
        )
        job = registry.spawn(
            session_id,
            user_id=user_id,
            message="Simulasikan penambahan armada",
            model_content="Simulasikan penambahan armada",
            attachment_ids=[],
        )
        events = [event async for event in registry.observe(session_id)]
        await job.task
        await registry.shutdown()
        return events

    events = asyncio.run(execute())
    assert len(model.calls) == 2
    if kind == "success":
        assert model.tool_response["status"] == "success"
        assert model.tool_response["result"]["baseline"]["outputs"]["total"] == 50
        assert model.tool_response["result"]["scenarios"][0]["outputs"]["total"]["delta"] == 10
    else:
        assert model.tool_response["status"] == "error"
        assert model.tool_response["code"] == kind
        assert "result" not in model.tool_response
    assert any(event.get("toolName") == "run_simulation" for event in events)
    assert not any(event["type"] == "error" for event in events)
    assert events[-1]["type"] == "done"
    streamed = "".join(event["content"] for event in events if event["type"] == "token")
    if kind == "success":
        assert "| Tambah dua armada | **60** | +10 | +20% |" in streamed
        assert "| Tambah lima armada | **75** | +25 | +50% |" in streamed
        assert streamed != model.answer
    else:
        assert "Belum ada hasil perhitungan baru" in streamed
        assert streamed != model.answer
    with factory() as db:
        messages = (
            db.query(Message).filter_by(session_id=session_id).order_by(Message.created_at).all()
        )
        assert [message.role for message in messages] == ["user", "assistant"]
        assert messages[-1].content == streamed
        payload = messages[-1].simulation_results
        visual_events = [e for e in events if e["type"] == "simulation_result"]
        if kind == "success":
            assert payload[0]["result"] == model.tool_response["result"]
            assert visual_events == [{"type": "simulation_result", "reports": payload}]
            assert events[-2] == visual_events[0]
        else:
            assert payload is None
            assert visual_events == []


def _single_definition():
    definition = json.loads(EXAMPLE.read_text())
    definition["scenarios"] = definition["scenarios"][:1]
    return definition


def _call_definition(definition, call_id="calculate"):
    return ModelChunk(type="tool_call", id=call_id, name="run_simulation", arguments=definition)


def _guard_turn(
    simulation_session, script, *, seed=False, registry=None, message="Permintaan simulasi uji"
):
    from app.chat.loop import run_turn
    from app.tools.builtin.run_simulation import RunSimulation
    from app.tools.context import ToolContext

    factory, session_id, user_id = simulation_session

    class Scripted:
        calls = 0

        async def stream(self, messages, tools):
            chunks = script[self.calls]
            self.calls += 1
            for chunk in chunks:
                yield chunk

    model = Scripted()

    async def execute():
        with factory() as db:
            session = db.get(ChatSession, session_id)
            ctx = ToolContext(
                user_id=user_id, session_id=session_id, db=db, client=None, embedder=None
            )
            if seed:
                await RunSimulation().execute(_single_definition(), ctx)
                if seed == "pending":
                    from app.simulation.conversation import request_clarification

                    request_clarification(ctx, "fleet", 5)
                    ctx.simulation_reply = None
            before = deepcopy(session.simulation_state)
            events = [
                e
                async for e in run_turn(
                    db=db,
                    session=session,
                    message=message,
                    registry=registry or build_turn_registry(),
                    model=model,
                    ctx=ctx,
                )
            ]
            after = deepcopy(session.simulation_state)
            assert events[-1]["type"] == "done"
            assistant_message = db.get(Message, events[-1]["messageId"])
            saved = assistant_message.content
            visual_events = [e for e in events if e["type"] == "simulation_result"]
            assert visual_events == (
                [{"type": "simulation_result", "reports": assistant_message.simulation_results}]
                if assistant_message.simulation_results
                else []
            )
            if "belum berhasil diselesaikan" in saved:
                assert assistant_message.simulation_results is None
            streamed = "".join(e.get("content", "") for e in events if e["type"] == "token")
            assert saved == streamed
            return events, saved, before, after

    return asyncio.run(execute())


def _tank_definition():
    origin = {"kind": "synthetic", "description": "Data contoh"}
    return {
        "title": "Persediaan air",
        "objective": "Bandingkan volume air",
        "parameters": [
            {
                "id": "tanks",
                "label": "Jumlah tangki fisik",
                "unit": "tangki",
                "baselineValue": 2,
                "integerOnly": True,
                "origin": origin,
            },
            {
                "id": "volume",
                "label": "Isi per tangki",
                "unit": "liter/tangki",
                "baselineValue": 12.5,
                "origin": origin,
            },
        ],
        "outputs": [
            {"id": "total", "label": "Total air", "unit": "liter", "expression": "tanks * volume"}
        ],
        "scenarios": [
            {
                "id": "three",
                "label": "Tiga tangki",
                "overrides": {"tanks": {"value": 3, "origin": origin}},
            }
        ],
    }


@pytest.mark.parametrize("flag", [{}, {"integerOnly": False}])
def test_set_total_keeps_saved_rule_and_previous_card(simulation_session, flag):
    definition = _tank_definition()
    events, _, _, initial = _guard_turn(
        simulation_session,
        [[_call_definition(definition)], [ModelChunk(type="text", text="Selesai.")]],
    )
    card = next(e["reports"][0] for e in events if e["type"] == "simulation_result")
    assert card["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"] == 37.5
    assert card["result"]["definition"]["parameters"][0]["integerOnly"] is True
    assert card["result"]["definition"]["parameters"][1]["integerOnly"] is False

    definition["parameters"][0].pop("integerOnly")
    definition["parameters"][0].update(flag)
    definition["scenarios"][0]["overrides"]["tanks"]["value"] = 3.5
    rounded = deepcopy(definition)
    rounded["scenarios"][0]["overrides"]["tanks"]["value"] = 4
    events, saved, before, after = _guard_turn(
        simulation_session,
        [[_call_definition(definition), _call_definition(rounded, "retry")]],
        message="Jadikan jumlah tangki fisiknya 3,5.",
    )
    assert "Jumlah tangki fisik harus berupa bilangan bulat." in saved
    assert "Berapa nilai bulat" in saved
    assert "```citya-choices\nGunakan nilai akhir 3 untuk Jumlah tangki fisik.\n" in saved
    assert "Gunakan nilai akhir 4 untuk Jumlah tangki fisik." in saved
    assert not any(e["type"] == "simulation_result" for e in events)
    assert initial == before == after
    factory, session_id, _ = simulation_session
    with factory() as db:
        answers = db.query(Message).filter_by(session_id=session_id, role="assistant").all()
        assert [answer.simulation_results for answer in answers if answer.simulation_results] == [
            [card]
        ]


def test_failed_first_definition_cannot_drop_integer_rule_on_retry(simulation_session):
    rejected = _tank_definition()
    rejected["parameters"][0].pop("origin")
    retry = _tank_definition()
    retry["parameters"][0].pop("integerOnly")
    retry["parameters"][0]["baselineValue"] = 3.5
    _, saved, before, after = _guard_turn(
        simulation_session, [[_call_definition(rejected)], [_call_definition(retry, "retry")]]
    )
    assert "Jumlah tangki fisik harus berupa bilangan bulat." in saved
    assert before is None and after is None


@pytest.mark.parametrize("seed", [False, True])
def test_failed_calculation_cannot_stream_or_save_false_success(simulation_session, seed):
    events, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({})],
            [
                ModelChunk(type="reasoning", text="HIDDEN_MANUAL_999"),
                ModelChunk(type="text", text="Simulasi berhasil: HIDDEN_MANUAL_999 ton/hari"),
            ],
        ],
        seed=seed,
    )
    assert "HIDDEN_MANUAL_999" not in saved
    assert not any("HIDDEN_MANUAL_999" in e.get("content", "") for e in events)
    assert "Data simulasi belum sesuai format" in saved
    assert before == after
    if seed:
        assert "sebelumnya bukan hasil permintaan ini" in saved


def test_division_by_zero_has_server_explanation(simulation_session):
    invalid = _single_definition()
    invalid["outputs"][0]["expression"] = "fleet / 0"
    _, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition(invalid)],
            [ModelChunk(type="text", text="HIDDEN_FALSE_RESULT")],
        ],
    )
    assert "pembagian dengan nol" in saved
    assert "HIDDEN_FALSE_RESULT" not in saved
    assert before == after


def test_later_successful_retry_releases_normal_answer(simulation_session):
    events, saved, _, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({})],
            [
                ModelChunk(type="text", text="HIDDEN_RETRY_MATH"),
                _call_definition(_single_definition(), "retry"),
            ],
            [ModelChunk(type="text", text="Kapasitas hasil engine: 60 ton/hari.")],
        ],
    )
    assert "| Tambah dua armada | **60** | +10 | +20% |" in saved
    assert not any("HIDDEN_RETRY_MATH" in e.get("content", "") for e in events)
    assert after["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"] == 60


@pytest.mark.parametrize("success_first", [False, True])
def test_mixed_round_is_not_reported_as_full_success(simulation_session, success_first):
    calls = [_call_definition(_single_definition(), "good"), _call_definition({}, "bad")]
    if not success_first:
        calls.reverse()
    _, saved, _, after = _guard_turn(
        simulation_session,
        [
            calls,
            [ModelChunk(type="text", text="HIDDEN_ALL_SCENARIOS_SUCCEEDED")],
        ],
    )
    assert "HIDDEN_ALL_SCENARIOS_SUCCEEDED" not in saved
    assert "Ada perhitungan pada pesan ini yang berhasil dan sudah tersimpan" in saved
    assert after["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"] == 60


def test_unrelated_tool_success_does_not_clear_simulation_failure(simulation_session):
    from app.tools.builtin.run_simulation import RunSimulation
    from app.tools.registry import ToolRegistry

    class OtherTool:
        name = "other"

        def schema(self):
            return {
                "type": "function",
                "function": {"name": self.name, "parameters": {"type": "object"}},
            }

        async def execute(self, args, ctx):
            return '{"status":"success","result":{}}'

    registry = ToolRegistry()
    registry.register(RunSimulation())
    registry.register(OtherTool())
    _, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({})],
            [ModelChunk(type="tool_call", id="other", name="other", arguments={})],
            [ModelChunk(type="text", text="HIDDEN_UNRELATED_SUCCESS")],
        ],
        registry=registry,
    )
    assert "HIDDEN_UNRELATED_SUCCESS" not in saved
    assert "Belum ada hasil perhitungan baru" in saved
    assert before == after


def test_iteration_cap_cannot_force_unverified_success(simulation_session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "max_tool_iterations", 1)
    _, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({})],
            [
                ModelChunk(type="text", text="HIDDEN_FORCED_SUCCESS"),
                _call_definition(_single_definition(), "ignored"),
            ],
        ],
    )
    assert "HIDDEN_FORCED_SUCCESS" not in saved
    assert "Belum ada hasil perhitungan baru" in saved
    assert before == after


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        "{}",
        '{"status":{}}',
        '{"status":"success"}',
        '{"status":"success","result":{}}',
    ],
)
def test_malformed_simulation_result_is_not_a_success(simulation_session, raw):
    from app.tools.registry import ToolRegistry

    class BrokenSimulation:
        name = "run_simulation"

        def schema(self):
            return {
                "type": "function",
                "function": {"name": self.name, "parameters": {"type": "object"}},
            }

        async def execute(self, args, ctx):
            return raw

    registry = ToolRegistry()
    registry.register(BrokenSimulation())
    _, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({})],
            [ModelChunk(type="text", text="HIDDEN_MALFORMED_SUCCESS")],
        ],
        registry=registry,
    )
    assert "HIDDEN_MALFORMED_SUCCESS" not in saved
    assert "Belum ada hasil perhitungan baru" in saved
    assert before == after


def test_unexpected_simulation_tool_exception_is_guarded(simulation_session, monkeypatch):
    from app.tools.builtin.run_simulation import RunSimulation

    async def broken(self, args, ctx):
        raise RuntimeError("INTERNAL_DETAIL_NOT_FOR_USER")

    monkeypatch.setattr(RunSimulation, "execute", broken)
    _, saved, _, _ = _guard_turn(
        simulation_session,
        [
            [_call_definition({})],
            [ModelChunk(type="text", text="HIDDEN_EXCEPTION_SUCCESS")],
        ],
    )
    assert "INTERNAL_DETAIL_NOT_FOR_USER" not in saved
    assert "HIDDEN_EXCEPTION_SUCCESS" not in saved
    assert "Belum ada hasil perhitungan baru" in saved


def test_success_then_later_failure_stays_partial(simulation_session):
    _, saved, _, after = _guard_turn(
        simulation_session,
        [
            [_call_definition(_single_definition(), "first")],
            [_call_definition({}, "second")],
            [ModelChunk(type="text", text="HIDDEN_LATER_FAILURE")],
        ],
    )
    assert "HIDDEN_LATER_FAILURE" not in saved
    assert "tidak berarti seluruh permintaan berhasil" in saved
    assert after["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"] == 60


def test_success_after_mixed_round_recovers(simulation_session):
    corrected = _single_definition()
    corrected["scenarios"][0]["overrides"]["fleet"]["value"] = 14
    events, saved, _, after = _guard_turn(
        simulation_session,
        [
            [_call_definition(_single_definition(), "good"), _call_definition({}, "bad")],
            [_call_definition(corrected, "corrected")],
            [ModelChunk(type="text", text="Hasil engine setelah koreksi: 70 ton/hari.")],
        ],
    )
    assert "| Tambah dua armada | **70** | +20 | +40% |" in saved
    assert after["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"] == 70

    assert [
        r["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"]
        for r in events[-2]["reports"]
    ] == [70]


def test_failed_calculation_can_recover_with_server_clarification(simulation_session):
    events, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({})],
            [
                ModelChunk(
                    type="tool_call",
                    id="clarify",
                    name="clarify_simulation",
                    arguments={"parameterId": "fleet", "amount": 5},
                )
            ],
        ],
        seed=True,
    )
    assert "dihitung dari mana" in saved
    assert after["pending"]["kind"] == "add"
    assert after["result"] == before["result"]
    assert events[-1]["type"] == "done"


def test_successful_engine_result_replaces_false_model_numbers_everywhere(simulation_session):
    events, saved, _, _ = _guard_turn(
        simulation_session,
        [
            [_call_definition(_single_definition())],
            [
                ModelChunk(type="reasoning", text="HIDDEN_SUCCESS_999"),
                ModelChunk(type="text", text="HIDDEN_SUCCESS_999, 900%, unsupported causality"),
            ],
        ],
    )
    assert "HIDDEN_SUCCESS_999" not in saved
    assert not any("HIDDEN_SUCCESS_999" in e.get("content", "") for e in events)
    assert "| Tambah dua armada | **60** | +10 | +20% |" in saved


def test_multiple_successes_in_one_round_show_each_report(simulation_session):
    second = _single_definition()
    second["title"] = "Skenario kedua"
    second["scenarios"][0]["overrides"]["fleet"]["value"] = 14
    events, saved, _, after = _guard_turn(
        simulation_session,
        [
            [_call_definition(_single_definition(), "a"), _call_definition(second, "b")],
            [ModelChunk(type="text", text="HIDDEN_EXTRA_COMPARISON")],
        ],
    )
    assert "HIDDEN_EXTRA_COMPARISON" not in saved
    assert "| **60** | +10 | +20% |" in saved
    assert "| **70** | +20 | +40% |" in saved
    assert after["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"] == 70

    assert [
        r["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"]
        for r in events[-2]["reports"]
    ] == [60, 70]


@pytest.mark.parametrize("wrapper", ["definition", "arguments"])
def test_wrapped_call_uses_existing_engine_display_and_saved_state(simulation_session, wrapper):
    _, saved, _, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({wrapper: _single_definition()})],
            [ModelChunk(type="text", text="HIDDEN_WRAPPED_MANUAL_MATH")],
        ],
    )
    assert "| Tambah dua armada | **60** | +10 | +20% |" in saved
    assert "HIDDEN_WRAPPED_MANUAL_MATH" not in saved
    assert after["activeScenarioId"] == "add_two"
    assert after["result"]["definition"]["parameters"][0]["baselineValue"] == 10
    assert "definition" not in after["result"]["definition"]
    assert after["result"]["scenarios"][0]["outputs"]["total"]["scenarioValue"] == 60


def test_bad_shape_then_corrected_envelope_recovers_without_manual_result(simulation_session):
    bad = _single_definition()
    bad["scenarios"] = json.dumps(bad["scenarios"])
    _, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({"definition": bad}, "bad_shape")],
            [_call_definition({"arguments": _single_definition()}, "corrected")],
            [ModelChunk(type="text", text="HIDDEN_COERCED_RESULT")],
        ],
        seed=True,
    )
    assert "HIDDEN_COERCED_RESULT" not in saved
    assert "| Tambah dua armada | **60** | +10 | +20% |" in saved
    assert after["revision"] == before["revision"] + 1


@pytest.mark.parametrize(
    "payload",
    [
        {"definition": {}, "scope": "other-session"},
        {"definition": {"arguments": {}}},
    ],
)
def test_rejected_envelope_preserves_previous_snapshot(simulation_session, payload):
    _, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition(payload)],
            [ModelChunk(type="text", text="HIDDEN_ENVELOPE_SUCCESS")],
        ],
        seed=True,
    )
    assert "HIDDEN_ENVELOPE_SUCCESS" not in saved
    assert before == after
    assert "sebelumnya bukan hasil permintaan ini" in saved


@pytest.mark.parametrize("wrapper", ["definition", "arguments"])
def test_envelope_cannot_overwrite_a_pending_reference_selection(simulation_session, wrapper):
    _, saved, before, after = _guard_turn(
        simulation_session,
        [
            [_call_definition({wrapper: _single_definition()}, "overwrite_attempt")],
            [ModelChunk(type="text", text="HIDDEN_PENDING_OVERWRITE")],
        ],
        seed="pending",
    )
    assert "HIDDEN_PENDING_OVERWRITE" not in saved
    assert "klarifikasi" in saved
    assert before == after
    assert after["pending"]["kind"] == "add"
