"""Every test row 3.8 removes, moves or renames is in the map (tests/retired.py, design 3.8)."""

import pytest
import retired
from levels import COLLECTED, WHOLE_SUITE
from retired import collection_problems, frozen_ids, load_map, map_problems

OLD = "tests/test_old.py::test_rule"
NEW = "tests/test_retired_tests.py::test_the_map_is_well_formed"


def test_the_map_is_well_formed():
    problems = map_problems(frozen_ids(), load_map())
    assert not problems, "\n".join(problems)


def test_the_old_tests_are_deleted_and_no_gap_is_left():
    """Design 3.8, commit 6: from the deletion on every entry is a replacement or a reason."""
    assert retired.DELETION_DONE
    gaps = [key for key, entry in load_map().items() if "gap" in entry]
    assert gaps == []
    assert not (retired.ROOT / "tests" / "port_reference").exists()


def test_every_test_gone_since_the_frozen_list_is_mapped(request):
    if not request.config.stash.get(WHOLE_SUITE, False):
        pytest.skip("needs the whole suite collected: run pytest without paths or with tests/")
    collected = request.config.stash[COLLECTED]
    problems = collection_problems(frozen_ids(), collected, load_map())
    assert not problems, "\n".join(problems)


def test_the_frozen_list_is_the_suite_before_row_3_8():
    ids = frozen_ids()
    assert len(ids) == len(set(ids)) == 4392
    assert ids[0] == "tests/core/screens/test_balance.py::test_balance_section"
    assert any(item.startswith("tests/port_reference/test_dispatcher.py::") for item in ids)


@pytest.mark.parametrize(
    "entry,expected",
    [
        ({}, "needs exactly one"),
        ({"replaced_by": [NEW], "gap": "4a", "note": "x"}, "needs exactly one"),
        ({"replaced_by": [], "note": "x"}, "non-empty list"),
        ({"replaced_by": ["tests/missing.py::test_x"], "note": "x"}, "missing file"),
        ({"replaced_by": [NEW]}, "needs a note"),
        ({"reason": "removed"}, "needs a cite"),
        ({"gap": "9", "note": "x"}, "must name a commit"),
        ({"gap": "4a"}, "needs a note"),
        ({"reason": "removed", "cite": "plan 4", "extra": 1}, "unknown field"),
    ],
)
def test_a_malformed_entry_is_refused(entry, expected):
    assert any(expected in problem for problem in map_problems([OLD], {OLD: entry}))


def test_an_unknown_key_is_refused():
    problems = map_problems([OLD], {"tests/test_new.py::test_x": {"gap": "4a", "note": "x"}})
    assert any("not an id of retired_tests.ids" in problem for problem in problems)


def test_a_gap_is_refused_once_the_old_tests_are_deleted():
    problems = map_problems([OLD], {OLD: {"gap": "4a", "note": "x"}}, deletion_done=True)
    assert any("gap left" in problem for problem in problems)
    assert not map_problems([OLD], {OLD: {"gap": "4a", "note": "x"}}, deletion_done=False)


def test_a_test_that_disappears_without_an_entry_is_reported():
    problems = collection_problems([OLD, NEW], [NEW], {})
    assert problems == [f"{OLD}: no longer collected and not in retired_tests.toml"]


def test_a_test_that_disappears_while_its_entry_is_a_gap_is_reported():
    problems = collection_problems([OLD], [], {OLD: {"gap": "4a", "note": "x"}})
    assert problems == [f"{OLD}: no longer collected but still a gap (4a)"]


def test_a_gap_for_a_test_still_collected_is_fine():
    assert not collection_problems([OLD], [OLD, NEW], {OLD: {"gap": "4a", "note": "x"}})


def test_a_replacement_must_be_collected_and_not_retired_itself():
    gone = {OLD: {"replaced_by": ["tests/test_new.py::test_y"], "note": "x"}}
    assert collection_problems([OLD], [NEW], gone) == [
        f"{OLD}: replaced_by is not collected: tests/test_new.py::test_y"
    ]
    other = "tests/test_old.py::test_other"
    circular = {OLD: {"replaced_by": [other], "note": "x"}, other: {"gap": "4a", "note": "x"}}
    assert collection_problems([OLD, other], [other], circular) == [
        f"{OLD}: replaced_by is itself retired: {other}"
    ]


def test_a_function_id_covers_its_parametrized_ids():
    table = {OLD: {"replaced_by": ["tests/test_new.py::test_p"], "note": "x"}}
    assert not collection_problems([OLD], ["tests/test_new.py::test_p[1]"], table)
