"""Panel username by the spec 5.4 rule: spec examples verbatim plus properties (plan row 1.5)."""

import hashlib
import re

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.panel_names import (
    MAX_BASE_LEN,
    MAX_SUBSCRIPTION_SEQ,
    MAX_TELEGRAM_BASE_LEN,
    PANEL_USERNAME_RE,
    MailSignup,
    PanelNameCollision,
    SubscriptionSeqExhausted,
    TelegramSignup,
    mail_base_candidates,
    panel_name_base,
    panel_username,
)

BOT = "k7m2x9"


class FakeBot:
    """Users of one bot: the base is computed at the first subscription, the counter only grows."""

    def __init__(self, code=BOT):
        self.code = code
        self.bases = {}  # user -> base
        self.next_seq = {}  # user -> next subscription number

    def subscribe(self, signup):
        if signup not in self.bases:
            taken = set(self.bases.values())
            self.bases[signup] = panel_name_base(self.code, signup, taken.__contains__)
            self.next_seq[signup] = 1
        seq = self.next_seq[signup]
        self.next_seq[signup] = seq + 1
        return panel_username(self.bases[signup], seq)


def tg(telegram_id):
    return TelegramSignup(telegram_id)


def mail(email):
    return MailSignup(email)


# The spec 5.4 table of examples for bot k7m2x9 of team k7m2xq, case labels quoted verbatim:
# (case, subscriptions in order, expected name of the last one).
SPEC_EXAMPLES = [
    ("Telegram ID 123456789", [tg(123456789)], "k7m2x9_tg_123456789"),
    (
        "тот же пользователь, вторая подписка",
        [tg(123456789), tg(123456789)],
        "k7m2x9_tg_123456789-2",
    ),
    (
        "подписку #2 переназначили другому, у прежнего владельца новая подписка",
        # Reassigned #2 keeps its name; the previous owner's counter does not roll back.
        [tg(123456789), tg(123456789), tg(123456789)],
        "k7m2x9_tg_123456789-3",
    ),
    ("почта Ivan.Petrov@gmail.com", [mail("Ivan.Petrov@gmail.com")], "k7m2x9_mail_ivan_petrov"),
    (
        "почта ivan@mail.ru, вторая подписка",
        [mail("ivan@mail.ru"), mail("ivan@mail.ru")],
        "k7m2x9_mail_ivan-2",
    ),
    (
        "почта ivan.2@mail.ru",
        [mail("ivan@mail.ru"), mail("ivan@mail.ru"), mail("ivan.2@mail.ru")],
        "k7m2x9_mail_ivan_2",
    ),
    (
        "коллизия: ivan.petrov@yandex.ru после ivan.petrov@gmail.com в том же боте",
        [mail("ivan.petrov@gmail.com"), mail("ivan.petrov@yandex.ru")],
        "k7m2x9_mail_ivan_petrov_c0d3",
    ),
    (
        "длинная почта alexander.konstantinopolsky@example.com",
        [mail("alexander.konstantinopolsky@example.com")],
        "k7m2x9_mail_alexander_konst_757e",
    ),
    (
        "импорт: пользователь источника с Telegram ID 987654321",
        [tg(987654321)],
        "k7m2x9_tg_987654321",
    ),
]


@pytest.mark.parametrize(
    ("case", "signups", "expected"), SPEC_EXAMPLES, ids=[row[0] for row in SPEC_EXAMPLES]
)
def test_spec_examples(case, signups, expected):
    bot = FakeBot()
    names = [bot.subscribe(signup) for signup in signups]
    assert names[-1] == expected
    assert len(set(names)) == len(names)


def test_spec_hashes_and_lengths():
    assert hashlib.sha256(b"ivan.petrov@yandex.ru").hexdigest().startswith("c0d3")
    assert hashlib.sha256(b"alexander.konstantinopolsky@example.com").hexdigest().startswith("757e")
    # A 27-character `local` is truncated to 15, 32 in total.
    assert len("alexander_konstantinopolsky") == 27
    assert len("k7m2x9_mail_alexander_konst_757e") == 32


def test_second_subscription_and_dotted_mail_do_not_collide():
    bot = FakeBot()
    bot.subscribe(mail("ivan@mail.ru"))
    assert bot.subscribe(mail("ivan@mail.ru")) == "k7m2x9_mail_ivan-2"
    assert bot.subscribe(mail("ivan.2@mail.ru")) == "k7m2x9_mail_ivan_2"


def test_telegram_base_is_never_hashed_and_ignores_the_check():
    def is_taken(_):
        raise AssertionError("a Telegram base needs no occupancy check")

    assert panel_name_base(BOT, tg(123456789), is_taken) == "k7m2x9_tg_123456789"


def test_telegram_id_range():
    longest = panel_name_base(BOT, tg(10**16 - 1), set().__contains__)
    assert len(longest) == MAX_TELEGRAM_BASE_LEN
    for bad in (0, -1, 10**16, True, "123", 1.0):
        with pytest.raises(ValueError):
            panel_name_base(BOT, tg(bad), set().__contains__)


@pytest.mark.parametrize(
    ("email", "base"),
    [
        ("Ivan.Petrov@gmail.com", "k7m2x9_mail_ivan_petrov"),
        ("__a..b--c__@example.com", "k7m2x9_mail_a_b_c"),
        ("Иван@пример.рф", "k7m2x9_mail_user"),
        ("+@example.com", "k7m2x9_mail_user"),
        ("a@b@example.com", "k7m2x9_mail_a_b"),
        ("a" * 20 + "@example.com", "k7m2x9_mail_" + "a" * 20),
    ],
)
def test_local_normalization(email, base):
    assert panel_name_base(BOT, mail(email), set().__contains__) == base


def test_local_longer_than_20_goes_straight_to_hash():
    email = "a" * 21 + "@example.com"
    h = hashlib.sha256(email.encode()).hexdigest()
    candidates = mail_base_candidates(BOT, email)
    assert candidates == (f"k7m2x9_mail_{'a' * 15}_{h[:4]}", f"k7m2x9_mail_{'a' * 11}_{h[:8]}")


def test_local_truncated_to_11_drops_trailing_underscore():
    # 24 normalized characters, the 11th is `_` and the 15th is not: only h8 shows the strip.
    _, h8 = mail_base_candidates(BOT, "abcdefghij.klmnopqrstuvw@example.com")
    assert h8 == "k7m2x9_mail_abcdefghij_995898d9"


def test_truncated_local_drops_trailing_underscore():
    email = "abcdefghijklmn.opqrstuvwxyz@example.com"  # the 15th normalized character is `_`
    h = hashlib.sha256(email.encode()).hexdigest()
    assert mail_base_candidates(BOT, email) == (
        f"k7m2x9_mail_abcdefghijklmn_{h[:4]}",
        f"k7m2x9_mail_abcdefghijk_{h[:8]}",
    )


def test_hash_is_of_lowercased_full_address():
    lower = hashlib.sha256(b"ivan.petrov@yandex.ru").hexdigest()
    assert mail_base_candidates(BOT, "Ivan.Petrov@Yandex.RU")[1].endswith("_" + lower[:4])


def test_h8_when_h4_is_taken_and_error_when_all_taken():
    email = "ivan.petrov@yandex.ru"
    plain, h4, h8 = mail_base_candidates(BOT, email)
    h = hashlib.sha256(email.encode()).hexdigest()
    assert h8 == f"k7m2x9_mail_ivan_petrov_{h[:8]}"
    assert panel_name_base(BOT, mail(email), {plain, h4}.__contains__) == h8
    with pytest.raises(PanelNameCollision) as error:
        panel_name_base(BOT, mail(email), {plain, h4, h8}.__contains__)
    assert error.value.candidates == (plain, h4, h8)
    assert not isinstance(error.value, Conflict)  # an alarm, not a refusal to the user


@pytest.mark.parametrize("code", ["K7M2X9", "k7m2x", "k7m2x99", "a7m2x9", "y7m2x9", "", None])
def test_bad_bot_code(code):
    with pytest.raises(ValueError):
        panel_name_base(code, tg(1), set().__contains__)


@pytest.mark.parametrize(
    "email",
    ["ivan", "", None, " ivan@mail.ru", "ivan@mail.ru\n", "iv an@mail.ru", "ivan@mail.ru\t"],
)
def test_bad_email(email):
    with pytest.raises(ValueError):
        panel_name_base(BOT, mail(email), set().__contains__)


def test_seq_limits():
    assert panel_username("k7m2x9_tg_1", MAX_SUBSCRIPTION_SEQ) == "k7m2x9_tg_1-999"
    with pytest.raises(SubscriptionSeqExhausted) as error:
        panel_username("k7m2x9_tg_1", MAX_SUBSCRIPTION_SEQ + 1)
    assert isinstance(error.value, Conflict)
    assert error.value.code == "subscription_seq_exhausted"
    for bad in (0, -1, True, "2", 2.0):
        with pytest.raises(ValueError):
            panel_username("k7m2x9_tg_1", bad)


@pytest.mark.parametrize("base", ["", "ab", "k7m2x9-tg-1", "K7M2X9_tg_1", "a" * 33, None])
def test_bad_base(base):
    with pytest.raises(ValueError):
        panel_username(base, 1)


# Properties.

bot_codes = st.text(alphabet="bcdfghjklmnpqrstvwxz0123456789", min_size=6, max_size=6)
telegram_ids = st.integers(min_value=1, max_value=10 ** (MAX_TELEGRAM_BASE_LEN - 10) - 1)
seqs = st.integers(min_value=1, max_value=MAX_SUBSCRIPTION_SEQ)
clean_text = st.text(max_size=60).filter(lambda s: "@" not in s and not re.search(r"\s", s))
# Dense around the 11/15/20 boundaries and `_` at the cut.
boundary_emails = st.builds(
    lambda local: f"{local}@example.com", st.text("ab._", min_size=10, max_size=30)
)
emails = st.one_of(
    st.emails(),
    st.builds(lambda local: f"{local}@example.com", clean_text),
    boundary_emails,
)
signups = st.one_of(st.builds(TelegramSignup, telegram_ids), st.builds(MailSignup, emails))


def parse_seq(name, base):
    return 1 if name == base else int(name.removeprefix(base + "-"))


def normalized_local(email):
    value = re.sub(r"[^a-z0-9_]", "_", email.rpartition("@")[0].lower())
    return re.sub(r"_+", "_", value).strip("_") or "user"


@given(bot_codes, signups, st.sets(st.text(max_size=40)), seqs)
def test_name_always_fits_panel_and_is_deterministic(code, signup, noise, seq):
    base = panel_name_base(code, signup, noise.__contains__)
    assert base == panel_name_base(code, signup, noise.__contains__)
    assert re.fullmatch(rf"[a-z0-9_]{{3,{MAX_BASE_LEN}}}", base)
    if isinstance(signup, TelegramSignup):
        assert len(base) <= MAX_TELEGRAM_BASE_LEN and base.startswith(code + "_tg_")
    else:
        assert base.startswith(code + "_mail_")
    name = panel_username(base, seq)
    assert PANEL_USERNAME_RE.fullmatch(name)
    assert name == panel_username(base, seq)
    assert parse_seq(name, base) == seq


@given(bot_codes, emails, st.data(), st.sets(st.text(max_size=40)))
def test_mail_base_is_first_free_candidate(code, email, data, noise):
    candidates = mail_base_candidates(code, email)
    taken = data.draw(st.sets(st.sampled_from(candidates))) | noise
    free = [candidate for candidate in candidates if candidate not in taken]
    if free:
        assert panel_name_base(code, mail(email), taken.__contains__) == free[0]
    else:
        with pytest.raises(PanelNameCollision) as error:
            panel_name_base(code, mail(email), taken.__contains__)
        assert error.value.candidates == candidates


@given(bot_codes, st.one_of(boundary_emails, emails))
def test_mail_candidates_match_the_rule(code, email):
    head = f"{code}_mail_"
    local = normalized_local(email)
    digest = hashlib.sha256(email.lower().encode()).hexdigest()
    candidates = mail_base_candidates(code, email)
    if len(local) <= 20:
        assert len(candidates) == 3 and candidates[0] == head + local
    else:
        assert len(candidates) == 2
    for candidate, (keep, size) in zip(candidates[-2:], [(15, 4), (11, 8)], strict=True):
        assert candidate.startswith(head) and candidate.endswith("_" + digest[:size])
        part = candidate[len(head) : -(size + 1)]
        assert part == local[:keep].rstrip("_")
    assert all(len(candidate) <= MAX_BASE_LEN for candidate in candidates)


@given(bot_codes, emails, st.sampled_from([" ", "\t", "\n", "\u00a0"]), st.booleans())
def test_mail_with_whitespace_is_rejected(code, email, space, at_edge):
    dirty = email + space if at_edge else email.replace("@", space + "@", 1)
    with pytest.raises(ValueError):
        panel_name_base(code, mail(dirty), set().__contains__)


@given(bot_codes, telegram_ids, telegram_ids)
def test_different_telegram_ids_get_different_bases(code, a, b):
    assume(a != b)
    free = set().__contains__
    assert panel_name_base(code, tg(a), free) != panel_name_base(code, tg(b), free)


@given(bot_codes, bot_codes, signups)
def test_different_bots_get_different_bases(code_a, code_b, signup):
    assume(code_a != code_b)
    free = set().__contains__
    assert panel_name_base(code_a, signup, free) != panel_name_base(code_b, signup, free)


@given(bot_codes, st.lists(signups, unique=True, max_size=12))
def test_users_of_one_bot_get_different_bases(code, users):
    bot = FakeBot(code)
    try:
        for user in users:
            bot.subscribe(user)
    except PanelNameCollision:
        return  # 8 hash characters matched: the job stops with an alarm
    assert len(set(bot.bases.values())) == len(users)


@given(bot_codes, st.lists(signups, min_size=1, max_size=4), st.lists(seqs, max_size=6))
def test_names_from_different_base_or_seq_never_match(code, users, numbers):
    bot = FakeBot(code)
    pairs = set()
    for user in users:
        if user not in bot.bases:
            bot.bases[user] = panel_name_base(code, user, set(bot.bases.values()).__contains__)
        pairs |= {(bot.bases[user], seq) for seq in [1, *numbers]}
    names = {panel_username(base, seq) for base, seq in pairs}
    assert len(names) == len(pairs)


@given(signups)
def test_seq_suffix_orders_subscriptions(signup):
    bot = FakeBot()
    names = [bot.subscribe(signup) for _ in range(5)]
    base = bot.bases[signup]
    assert names[0] == base
    assert [parse_seq(name, base) for name in names] == [1, 2, 3, 4, 5]
    assert all(name == f"{base}-{i}" for i, name in enumerate(names[1:], start=2))
