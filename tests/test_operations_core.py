"""Operations queue model: filter validation, paging and the JSON shape of the API (plan 3.5)."""

from datetime import UTC, datetime, timedelta

import pytest
from werkzeug.datastructures import MultiDict

from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.operations import (
    KINDS,
    STATE_GROUPS,
    OperationDetail,
    OperationFilter,
    OperationRecord,
    OperationsPage,
    Resolution,
    ResolutionEntry,
    decode_cursor,
    paginate,
    parse_filter,
    since_param,
    to_json,
)

T0 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


def record(kind="job", identifier="3f2a91c4-aaaa", minutes=0, state="review", **values):
    return OperationRecord(
        kind=kind, id=identifier, state=state, created_at=T0 + timedelta(minutes=minutes), **values
    )


def test_record_json_shape_is_defined_by_the_core():
    item = record(
        details=(("Тип задачи", "provision"), ("Попыток", "3")),
        hint="Выдача доступа ожидает восстановления.",
        token="abc",
        can_resolve=True,
    )
    page = OperationsPage(
        records=(item,),
        counts={"job": 1, "checkout": 2},
        checked_at=T0 + timedelta(minutes=125),
        next_cursor=None,
        recent=(
            ResolutionEntry(
                actor="7",
                actor_label="@owner",
                at=T0,
                comment="Проверено.",
                kind="checkout",
                id="c1",
            ),
        ),
    )
    assert to_json(page) == {
        "records": [
            {
                "kind": "job",
                "kind_label": "Фоновая задача",
                "id": "3f2a91c4-aaaa",
                "short_id": "3f2a91",
                "state": "review",
                "state_label": "на проверке",
                "created_at": "2026-11-30T10:00:00+00:00",
                "age_seconds": 7500,
                "age_label": "2 ч",
                "details": [
                    {"label": "Тип задачи", "value": "provision"},
                    {"label": "Попыток", "value": "3"},
                ],
                "hint": "Выдача доступа ожидает восстановления.",
                "token": "abc",
                "can_resolve": True,
                "resolved": False,
            }
        ],
        "counts": {
            "job": 1,
            "order": 0,
            "payment_event": 0,
            "provider_operation": 0,
            "delivery": 0,
            "checkout": 2,
        },
        "total": 3,
        "next_cursor": None,
        "truncated": False,
        "checked_at": "2026-11-30T12:05:00+00:00",
        "recent": [
            {
                "kind": "checkout",
                "id": "c1",
                "short_id": "c1",
                "actor": "7",
                "actor_label": "@owner",
                "at": "2026-11-30T10:00:00+00:00",
                "comment": "Проверено.",
            }
        ],
    }
    detail = OperationDetail(record=item, checked_at=T0, journal=page.recent)
    assert to_json(detail)["record"]["age_label"] == "0 мин"
    assert to_json(detail)["journal"][0]["actor_label"] == "@owner"
    assert to_json(page.recent[0]) == {"resolution": to_json(page)["recent"][0]}
    error = DomainError("operation_review_stale", "Запись изменилась.", 409)
    assert to_json(error) == {"error": "Запись изменилась.", "code": "operation_review_stale"}
    with pytest.raises(TypeError):
        to_json(item)  # a bare record needs the moment its age counts from
    assert to_json(item, T0)["age_seconds"] == 0


def test_filter_from_query_arguments():
    query = MultiDict(
        [
            ("kind", "job,checkout"),
            ("kind", "order"),
            ("state", "review,manual_review"),
            ("since", "2026-11-30T10:00:00Z"),
            ("limit", "20"),
        ]
    )
    parsed = parse_filter(query)
    assert parsed.kinds == ("job", "checkout", "order")
    assert parsed.states == ("review", "manual_review")
    assert parsed.since == T0 and parsed.limit == 20 and parsed.cursor is None
    assert parse_filter({}) == OperationFilter()
    assert parse_filter({"since": "2026-11-30T13:00:00+03:00"}).since == T0
    assert parse_filter({"since": "2026-11-30T10:00:00"}).since == T0  # naive means UTC
    assert since_param(T0 + timedelta(microseconds=900)) == "2026-11-30T10:00:00Z"


@pytest.mark.parametrize(
    "query, message",
    [
        ({"kind": "invoice"}, "Неизвестный вид записи: invoice."),
        ({"state": "lost"}, "Неизвестное состояние записи: lost."),
        ({"since": "вчера"}, "Время в фильтре указано неверно."),
        ({"limit": "51"}, "Размер страницы должен быть от 1 до 50."),
        ({"limit": "0"}, "Размер страницы должен быть от 1 до 50."),
        ({"limit": "много"}, "Размер страницы должен быть от 1 до 50."),
        ({"cursor": "not-a-cursor"}, "Ссылка на страницу списка устарела."),
        # Extreme dates with an offset overflow on conversion to UTC: a 400, not a 500.
        ({"since": "0001-01-01T00:00:00+01:00"}, "Время в фильтре указано неверно."),
        ({"since": "9999-12-31T23:59:59-01:00"}, "Время в фильтре указано неверно."),
        (
            {"cursor": "MDAwMS0wMS0wMVQwMDowMDowMCswMTowMHxqb2I6ajE"},
            "Ссылка на страницу списка устарела.",
        ),
    ],
)
def test_invalid_filter_has_a_clear_russian_error(query, message):
    with pytest.raises(DomainError) as error:
        parse_filter(query)
    assert error.value.code == "operations_filter_invalid" and error.value.status == 400
    assert error.value.message.startswith(message)
    assert "—" not in error.value.message


def test_pages_are_newest_first_and_the_cursor_neither_skips_nor_repeats():
    records = [record(identifier=f"job-{index}", minutes=index // 2) for index in range(7)]
    records.append(record(kind="checkout", identifier="old", minutes=-60, state="paid"))
    seen, cursor = [], None
    while True:
        page, cursor = paginate(records, OperationFilter(limit=3, cursor=cursor))
        seen.extend(item.id for item in page)
        if cursor is None:
            break
        assert decode_cursor(cursor)
    assert seen == ["job-6", "job-4", "job-5", "job-2", "job-3", "job-0", "job-1", "old"]
    only, _ = paginate(records, OperationFilter(kinds=("checkout",), states=("paid",)))
    assert [item.id for item in only] == ["old"]
    recent, _ = paginate(records, OperationFilter(since=T0 + timedelta(minutes=3)))
    assert [item.id for item in recent] == ["job-6"]


def test_filter_built_in_code_rejects_an_overflowing_since():
    from datetime import timezone

    with pytest.raises(DomainError) as error:
        OperationFilter(since=datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=1))))
    assert error.value.status == 400


def test_resolution_validates_the_comment():
    resolution = Resolution(kind="job", id="j1", token="t", actor=7, comment="  Проверено.  ")
    assert resolution.comment == "Проверено."
    assert Resolution(kind="job", id="j1", token="t", actor=7).comment == ""
    with pytest.raises(DomainError) as long:
        Resolution(kind="job", id="j1", token="t", actor=7, comment="я" * 501)
    assert long.value.status == 400 and "500" in long.value.message
    Resolution(kind="job", id="j1", token="t", actor=7, comment="я" * 500)
    with pytest.raises(DomainError) as unknown:
        Resolution(kind="invoice", id="j1", token="t", actor=7)
    assert unknown.value.status == 404
    with pytest.raises(DomainError) as missing_token:
        Resolution(kind="job", id="j1", token="", actor=7)
    assert missing_token.value.code == "operation_review_stale"


def test_state_groups_cover_every_state_once():
    states = [state for _, group in STATE_GROUPS for state in group]
    assert len(states) == len(set(states))
    assert dict(STATE_GROUPS)["на проверке"] == ("review", "manual_review", "fulfilled")
    assert len(KINDS) == 6
