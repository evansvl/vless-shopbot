"""Contracts of SettingsSource, SettingsEditor, Legal, Storefront, BotDirectory and Clock."""

from __future__ import annotations

from datetime import timedelta

from ...errors import SettingsInvalid
from ...models import LoadedSettings
from ...settings import SettingsForm, ShopSettings
from ._support import NotApplicable, contract
from .harness import Harness

# One valid and two invalid values for the editor contracts.
VALID_PATCH = {"brand.name": "Example VPN Plus"}
INVALID_PATCH = {"trial.days": -1, "payments.stars_rate": "not a number"}


@contract("SettingsSource")
async def load_gives_valid_settings(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    loaded = await b.settings.load(s)
    assert isinstance(loaded, LoadedSettings) and loaded.warnings == ()
    first, second = loaded.settings, (await b.settings.load(s)).settings
    assert isinstance(first, ShopSettings)
    assert ShopSettings.model_validate(first.model_dump()) == first
    assert first == second
    revision = await b.settings.revision(s)
    assert isinstance(revision, str) and revision
    assert await b.settings.revision(s) == revision


@contract("SettingsSource")
async def invalid_stored_value_is_kept_with_a_warning(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    before = (await b.settings.load(s)).settings
    await h.store_raw_setting(s, "trial.days", -5)
    await h.store_raw_setting(s, "brand.name", "Example VPN Old")
    await h.store_raw_setting(s, "texts.overrides", {"about": "<script>x</script>"})
    loaded = await b.settings.load(s)
    assert isinstance(loaded.settings, ShopSettings)
    assert ShopSettings.model_validate(loaded.settings.model_dump()) == loaded.settings
    assert loaded.settings.trial.days == before.trial.days, "the invalid value is not used"
    assert loaded.settings.brand.name == "Example VPN Old", "valid stored values still apply"
    assert [w.path for w in loaded.warnings] == ["trial.days", "texts.overrides.about"]
    assert all(w.message for w in loaded.warnings)
    again = await b.settings.load(s)
    assert again.warnings == loaded.warnings, "the stored value is kept, not erased"


@contract("SettingsSource")
async def shops_have_separate_settings(h: Harness) -> None:
    a, other = await h.new_shop(), await h.new_shop()
    editor = h.settings_editor(a)
    if editor is None:
        raise NotApplicable("no settings editor")
    before = (await h.backends(other).settings.load(other)).settings
    revision = await h.backends(other).settings.revision(other)
    await editor.save(VALID_PATCH, "owner")
    loaded = (await h.backends(a).settings.load(a)).settings
    assert loaded.brand.name == VALID_PATCH["brand.name"]
    assert (await h.backends(other).settings.load(other)).settings == before
    assert await h.backends(other).settings.revision(other) == revision


@contract("SettingsEditor")
async def save_applies_a_valid_patch(h: Harness) -> None:
    s = await h.new_shop()
    editor = h.settings_editor(s)
    if editor is None:
        raise NotApplicable("no settings editor")
    b = h.backends(s)
    revision = await b.settings.revision(s)
    saved = await editor.save(VALID_PATCH, "owner")
    assert saved.brand.name == VALID_PATCH["brand.name"]
    assert (await b.settings.load(s)).settings == saved
    assert await b.settings.revision(s) != revision


@contract("SettingsEditor")
async def save_rejects_an_invalid_patch_and_writes_nothing(h: Harness) -> None:
    s = await h.new_shop()
    editor = h.settings_editor(s)
    if editor is None:
        raise NotApplicable("no settings editor")
    b = h.backends(s)
    before, revision = (await b.settings.load(s)).settings, await b.settings.revision(s)
    patch = {**VALID_PATCH, **INVALID_PATCH}
    try:
        await editor.save(patch, "owner")
    except SettingsInvalid as error:
        paths = {e.path for e in error.errors}
        assert set(INVALID_PATCH) <= paths, paths
        assert all(e.message for e in error.errors)
    else:
        raise AssertionError("an invalid patch was saved")
    assert (await b.settings.load(s)).settings == before
    assert await b.settings.revision(s) == revision


@contract("SettingsEditor")
async def form_shows_saved_values(h: Harness) -> None:
    s = await h.new_shop()
    editor = h.settings_editor(s)
    if editor is None:
        raise NotApplicable("no settings editor")
    form = await editor.form()
    assert isinstance(form, SettingsForm)
    fields = {f.path: f for g in form.groups for f in g.fields}
    settings = (await h.backends(s).settings.load(s)).settings
    assert fields["brand.name"].value == settings.brand.name


@contract("Legal")
async def current_gives_terms_and_policy(h: Harness) -> None:
    s = await h.new_shop()
    docs = await h.backends(s).legal.current(s)
    assert docs is not None
    assert (docs.terms.kind, docs.policy.kind) == ("terms", "policy")
    assert docs.terms.url.startswith("https://") and docs.refund_url.endswith("#refund")
    assert docs.terms.conditions_hash and docs.policy.conditions_hash


@contract("Storefront")
async def status_follows_the_shop(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    status = await b.storefront.status(s)
    assert status.can_sell_new and status.can_renew
    assert status.merchant_ok and status.stars_ok
    await h.close_sales(s)
    closed = await b.storefront.status(s)
    assert not closed.can_sell_new and closed.reasons
    assert (await h.backends(other).storefront.status(other)).can_sell_new


@contract("BotDirectory")
async def resolve_finds_the_bot_and_its_state(h: Harness) -> None:
    directory = h.directory()
    if directory is None:
        raise NotApplicable("no bot directory")
    s, other = await h.new_shop(), await h.new_shop()
    handle = await directory.resolve(s.bot_id)
    assert handle is not None and handle.scope == s and handle.active and handle.token
    assert await directory.resolve("unknown-bot") is None
    await h.deactivate_bot(s)
    handle = await directory.resolve(s.bot_id)
    assert handle is not None and not handle.active
    other_handle = await directory.resolve(other.bot_id)
    assert other_handle is not None and other_handle.active and other_handle.scope == other


@contract("Clock")
async def now_is_utc(h: Harness) -> None:
    s = await h.new_shop()
    clock = h.backends(s).clock
    now = clock.now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
    await h.advance(timedelta(hours=1))
    assert clock.now() >= now + timedelta(hours=1)
