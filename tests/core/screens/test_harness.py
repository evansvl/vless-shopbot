"""Tests of the screen parity harness itself: runner, comparator, deviations, registry.

The example scenario `main_menu_trial` runs with the stand-in menu of `dummy.py`; the same
example runs on Postgres in tests/standalone/screens.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from vless_shopbot_core.bot import SCREEN_MODULES

from . import compare as compare_module
from . import dummy, update_reference
from .compare import (
    SNAPSHOTS,
    Deviation,
    check,
    compare,
    load_deviations,
    normalise,
    reference,
)
from .fixture import Fixture, verify_seed
from .runner import open_world, run_scenario
from .scenarios import RENAMED, ROW_MODULES, SCENARIOS, STAND_INS

EXAMPLE = "main_menu_trial"


async def record(backend, screens, steps=(("send", "/start"),), fixture=Fixture(trial=True)):
    recording, _ = await run_scenario(backend, EXAMPLE, fixture, steps, screens=screens)
    return recording


def paths(outcome):
    return [line.split("\n")[0] for line in outcome.problems]


# The example


async def test_example_matches_its_snapshot(memory_screens):
    recording = await record(memory_screens, [dummy.register])
    # The real menu of row 3.2 declares deviations for this scenario; the stand-in has none.
    outcome = compare(EXAMPLE, recording, backend="memory", deviations=[])
    assert outcome.ok, outcome.problems
    # The recording keeps the core's own callbacks for reading; the comparator ignores them.
    [cell] = recording["steps"][0]["calls"][0]["keyboard"][0]
    assert cell["callback"] == "catalog <token 1>"
    assert cell["data"] == {"intent": "purchase"}


async def test_changed_text_is_caught(memory_screens):
    recording = await record(memory_screens, [dummy.broken(title="Меню")])
    outcome = compare(EXAMPLE, recording, backend="memory", deviations=[])
    assert paths(outcome) == ["undeclared difference at steps[0].calls[0].text"]
    with pytest.raises(AssertionError, match="steps\\[0\\].calls\\[0\\].text"):
        check(EXAMPLE, recording, backend="memory")


async def test_changed_button_order_is_caught(memory_screens):
    recording = await record(memory_screens, [dummy.broken(order=[0, 2, 1, 3])])
    outcome = compare(EXAMPLE, recording, backend="memory", deviations=[])
    assert "undeclared difference at steps[0].calls[0].keyboard[1][0].text" in paths(outcome)
    assert "undeclared difference at steps[0].calls[0].keyboard[2][0].text" in paths(outcome)


@pytest.mark.parametrize("style", [None, "success"])
async def test_changed_style_is_caught(memory_screens, style):
    recording = await record(memory_screens, [dummy.broken(style=style)])
    outcome = compare(EXAMPLE, recording, backend="memory", deviations=[])
    assert paths(outcome) == ["undeclared difference at steps[0].calls[0].keyboard[0][0].style"]


def test_normalisation_ignores_callback_encoding_and_get_me():
    expected = reference(EXAMPLE)
    actual = copy.deepcopy(expected)
    call = actual["steps"][0]["calls"]
    call[0]["keyboard"][0][0] |= {"callback": "m:AbCdEfGhIjKlMnOp", "data": {"key": "x"}}
    call[0]["keyboard"][1][1] |= {"callback": "a:subscriptions"}
    del call[0]["keyboard"][1][0]["data"]
    call.insert(0, {"method": "get_me"})
    assert compare(EXAMPLE, actual, backend="memory", deviations=[]).ok


@pytest.mark.parametrize(
    "change, path",
    [
        ({"url": "https://example.test/other"}, "keyboard[0][0].url"),
        ({"text": "Каталог"}, "keyboard[0][0].text"),
        ({"callback": None, "url": "https://example.test/"}, "keyboard[0][0].callback"),
    ],
)
def test_button_fields_are_compared_exactly(change, path):
    actual = copy.deepcopy(reference(EXAMPLE))
    cell = actual["steps"][0]["calls"][0]["keyboard"][0][0]
    cell |= change
    if cell.get("callback") is None:
        cell.pop("callback")
    outcome = compare(EXAMPLE, actual, backend="memory", deviations=[])
    assert f"undeclared difference at steps[0].calls[0].{path}" in paths(outcome)


def test_parse_mode_method_and_extra_calls_are_compared():
    actual = copy.deepcopy(reference(EXAMPLE))
    calls = actual["steps"][0]["calls"]
    calls[0] |= {"method": "edit", "parse_mode": None}
    calls.append({"method": "answer_callback", "text": None})
    outcome = compare(EXAMPLE, actual, backend="memory", deviations=[])
    assert paths(outcome) == [
        "undeclared difference at steps[0].calls[0].method",
        "undeclared difference at steps[0].calls[0].parse_mode",
        "undeclared difference at steps[0].calls[1]",
    ]


# Deviations


def _text_changed():
    actual = copy.deepcopy(reference(EXAMPLE))
    actual["steps"][0]["calls"][0]["text"] = "<b>Меню</b>"
    return actual


def deviation(**fields):
    values = {
        "scenario": EXAMPLE,
        "path": "steps[0].calls[0].text",
        "row": "3.2",
        "reason": "test",
    }
    return Deviation(**(values | fields))


def test_declared_deviation_is_allowed_and_reported():
    accepted = deviation(now="<b>Меню</b>")
    outcome = compare(EXAMPLE, _text_changed(), backend="memory", deviations=[accepted])
    assert outcome.ok and outcome.applied == [accepted]
    # A path covers everything below it.
    whole_step = deviation(path="steps[0].calls")
    assert compare(EXAMPLE, _text_changed(), backend="memory", deviations=[whole_step]).ok


def test_deviation_with_another_pinned_value_fails():
    outcome = compare(
        EXAMPLE, _text_changed(), backend="memory", deviations=[deviation(now="<b>Другое</b>")]
    )
    assert paths(outcome) == [
        "deviation pins another value: main_menu_trial steps[0].calls[0].text (row 3.2): test"
    ]


def test_stale_deviation_fails():
    outcome = compare(EXAMPLE, reference(EXAMPLE), backend="memory", deviations=[deviation()])
    assert [p.split(":")[0] for p in outcome.problems] == ["stale deviation, nothing differs there"]


def test_deviation_of_another_backend_or_scenario_does_not_apply():
    for other in (deviation(backend="standalone"), deviation(scenario="main_menu")):
        outcome = compare(EXAMPLE, _text_changed(), backend="memory", deviations=[other])
        assert paths(outcome) == ["undeclared difference at steps[0].calls[0].text"]


def test_applied_deviations_are_listed_in_the_terminal_summary(monkeypatch):
    class Reporter:
        lines: list[str] = []

        def section(self, title):
            self.lines.append("== " + title)

        def write_line(self, line):
            self.lines.append(line)

    monkeypatch.setattr(compare_module, "APPLIED", [])
    accepted = deviation(now="<b>Меню</b>")
    monkeypatch.setattr(compare_module, "load_deviations", lambda: [accepted])
    check(EXAMPLE, _text_changed(), backend="memory")
    check(EXAMPLE, _text_changed(), backend="memory")
    reporter = Reporter()
    compare_module.report(reporter)
    assert reporter.lines[1:] == [f"memory: {accepted.describe()}"]
    assert compare_module.APPLIED == []


def test_deviations_file_is_valid_and_names_known_scenarios():
    for item in load_deviations():
        assert item.scenario in SCENARIOS, item.describe()
        assert item.row in ROW_MODULES or item.row.startswith("3."), item.describe()


@pytest.mark.parametrize(
    "toml, error",
    [
        ('[[main_menu]]\npath = "steps[0].calls[0].text"\nrow = "3.2"\n', "`reason`"),
        ('[[main_menu]]\npath = "calls[0]"\nrow = "3.2"\nreason = "r"\n', "bad path"),
        ('[[main_menu]]\npath = "steps[0]"\nrow = "3.2"\nreason = "r"\nwhy = 1\n', "unknown"),
        ('[main_menu]\npath = "steps[0]"\n', "array of tables"),
        ('[[main_menu]]\npath = "steps[0]"\nrow = "3.2"\nreason = "r"\nbackend = "x"\n', "backend"),
    ],
)
def test_bad_deviation_entries_are_refused(tmp_path, toml, error):
    path = tmp_path / "deviations.toml"
    path.write_text(toml, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        load_deviations(path)


# The reference stays as it is


async def test_snapshot_update_does_not_touch_the_reference(memory_screens, monkeypatch):
    monkeypatch.setenv("SNAPSHOT_UPDATE", "1")
    before = (SNAPSHOTS / f"{EXAMPLE}.json").read_bytes()
    recording = await record(memory_screens, [dummy.broken(title="Меню")])
    with pytest.raises(AssertionError):
        check(EXAMPLE, recording, backend="memory")
    assert (SNAPSHOTS / f"{EXAMPLE}.json").read_bytes() == before


def test_update_command_refuses_while_the_old_test_exists(tmp_path, capsys):
    out = tmp_path / "snapshots"
    out.mkdir()
    code = update_reference.main([EXAMPLE], snapshots=out)
    assert code == 2 and "deviations.toml" in capsys.readouterr().out
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("name, message", [("nope", "unknown"), ("main_menu", "pending")])
def test_update_command_refuses_unknown_and_pending_scenarios(tmp_path, capsys, name, message):
    if name in SCENARIOS and not SCENARIOS[name].pending:
        pytest.skip("main_menu runs already")
    out = tmp_path / "snapshots"
    out.mkdir()
    code = update_reference.main([name], snapshots=out, old_test=tmp_path / "gone.py")
    assert code == 2 and message in capsys.readouterr().out
    assert list(out.iterdir()) == []


# Runner


async def test_runner_steps_press_repeat_callback_and_do(memory_screens):
    done = []

    async def mark(world):
        done.append(world.seeded.customer_id)

    steps = (
        ("send", "/start"),
        ("press", "Каталог"),
        ("do", mark),
        ("repeat", "Каталог"),
        ("callback", "s:expired"),
    )
    recording = await record(memory_screens, [dummy.register], steps)
    labels = [step["step"] for step in recording["steps"]]
    assert labels == [
        "send: /start",
        "press: Каталог",
        "do: mark",
        "repeat: Каталог",
        "callback: s:expired",
    ]
    assert done and recording["steps"][2]["calls"] == []
    press = recording["steps"][1]["calls"]
    assert press == [
        {"method": "answer_callback", "text": None},
        {
            "method": "edit",
            "parse_mode": "HTML",
            "text": "Каталог",
            "keyboard": [[{"text": "Сайт", "url": "https://vpn.example/"}]],
        },
    ]
    # An unknown button gets the stale screen of the middleware.
    stale = recording["steps"][4]["calls"]
    assert [c["method"] for c in stale] == ["answer_callback", "send"]


async def test_press_needs_the_button_on_the_last_screen(memory_screens):
    steps = (("send", "/start"), ("press", "Каталог"), ("press", "Профиль"))
    with pytest.raises(AssertionError, match="not on the last screen"):
        await record(memory_screens, [dummy.register], steps)


async def test_unexpected_error_screen_fails_with_its_cause(memory_screens):
    def register(router, deps):
        @router.message()
        async def boom(message, ctx):
            raise RuntimeError("screen bug")

    with pytest.raises(AssertionError, match="(?s)error screen.*RuntimeError: screen bug"):
        await record(memory_screens, [register])


async def test_seeded_shop_has_the_snapshot_data(memory_screens):
    world = await open_world(memory_screens, Fixture(trial=True))
    try:
        await verify_seed(world.harness.backends(world.scope), world.seeded)
    finally:
        await world.close()
    assert world.seeded.gaps == []


# Registry


def _snapshot_label(value: str) -> str:
    return STAND_INS.get(value) or RENAMED.get(value, value)


def test_registry_covers_every_snapshot_with_the_same_steps():
    files = {path.stem for path in Path(SNAPSHOTS).glob("*.json")}
    assert set(SCENARIOS) == files
    for name, scenario in SCENARIOS.items():
        expected = [step["step"] for step in reference(name)["steps"]]
        labels = [
            f"{kind}: {value.__name__ if kind == 'do' else _snapshot_label(value)}"
            for kind, value in scenario.steps
        ]
        assert labels == expected, name
        assert set(scenario.rows) <= set(ROW_MODULES), name


def test_a_scenario_runs_once_its_rows_landed():
    for scenario in SCENARIOS.values():
        landed = all(module in SCREEN_MODULES for module in scenario.modules)
        assert scenario.pending is not landed


def test_normalised_reference_keeps_texts_and_labels():
    normal = normalise(reference(EXAMPLE))
    text = json.dumps(normal, ensure_ascii=False)
    assert "Меню Example VPN" in text and "<token" not in text and '"data"' not in text


def _pinned(now, text):
    actual = copy.deepcopy(reference(EXAMPLE))
    actual["steps"][0]["calls"][0]["text"] = text
    pin = Deviation(EXAMPLE, "steps[0].calls[0].text", "3.5", "example", now=now)
    return compare(EXAMPLE, actual, backend="memory", deviations=[pin])


def test_a_pinned_payment_id_matches_any_id_but_the_same_one_everywhere():
    """`<payment>` in `now` stands for the payment id, which differs between backends."""
    now = "Заказ <payment>, итого 99 ₽. Счёт <payment>."
    assert _pinned(now, "Заказ pay-3, итого 99 ₽. Счёт pay-3.").ok
    uuid = "1b3c3db9-31e9-4d93-9c14-e4a98bdd5370"
    assert _pinned(now, f"Заказ {uuid}, итого 99 ₽. Счёт {uuid}.").ok
    assert not _pinned(now, "Заказ pay-3, итого 98 ₽. Счёт pay-3.").ok, "amounts stay exact"
    assert not _pinned(now, "Заказ pay-3, итого 99 ₽. Счёт pay-4.").ok, "one id throughout"
