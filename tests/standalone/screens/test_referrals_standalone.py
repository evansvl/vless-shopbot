"""Row 3.11 flows of tests/core/screens/test_referrals.py on standalone Postgres."""

from __future__ import annotations

from core.screens.test_referrals import (
    a_method_switched_off_meanwhile_saves_nothing_flow,
    a_send_no_amount_can_pass_goes_to_the_section_flow,
    an_old_cancel_button_leaves_the_next_request_flow,
    an_old_send_after_a_cancel_creates_nothing_flow,
    bind_details_flow,
    cancel_a_request_flow,
    cancel_after_the_owner_decided_flow,
    details_changed_before_the_send_flow,
    entries_come_back_where_they_came_from_flow,
    leftovers_with_withdrawal_off_flow,
    one_request_at_a_time_flow,
    program_off_keeps_only_the_money_flow,
    refused_details_are_deleted_too_flow,
    section_like_the_old_bot_flow,
    three_levels_flow,
    withdraw_by_one_method_flow,
    withdraw_chooses_among_saved_accounts_flow,
    withdraw_everything_flow,
    withdraw_without_details_flow,
    withdrawal_block_flow,
)


async def test_section_like_the_old_bot_on_standalone(standalone_screens):
    await section_like_the_old_bot_flow(standalone_screens)


async def test_three_levels_on_standalone(standalone_screens):
    await three_levels_flow(standalone_screens)


async def test_withdrawal_block_on_standalone(standalone_screens):
    await withdrawal_block_flow(standalone_screens)


async def test_leftovers_with_withdrawal_off_on_standalone(standalone_screens):
    await leftovers_with_withdrawal_off_flow(standalone_screens)


async def test_program_off_keeps_only_the_money_on_standalone(standalone_screens):
    await program_off_keeps_only_the_money_flow(standalone_screens)


async def test_entries_come_back_where_they_came_from_on_standalone(standalone_screens):
    await entries_come_back_where_they_came_from_flow(standalone_screens)


async def test_bind_details_on_standalone(standalone_screens):
    await bind_details_flow(standalone_screens)


async def test_refused_details_are_deleted_too_on_standalone(standalone_screens):
    await refused_details_are_deleted_too_flow(standalone_screens)


async def test_a_method_switched_off_meanwhile_saves_nothing_on_standalone(standalone_screens):
    await a_method_switched_off_meanwhile_saves_nothing_flow(standalone_screens)


async def test_withdraw_by_one_method_on_standalone(standalone_screens):
    await withdraw_by_one_method_flow(standalone_screens)


async def test_withdraw_everything_on_standalone(standalone_screens):
    await withdraw_everything_flow(standalone_screens)


async def test_withdraw_chooses_among_saved_accounts_on_standalone(standalone_screens):
    await withdraw_chooses_among_saved_accounts_flow(standalone_screens)


async def test_withdraw_without_details_on_standalone(standalone_screens):
    await withdraw_without_details_flow(standalone_screens)


async def test_details_changed_before_the_send_on_standalone(standalone_screens):
    await details_changed_before_the_send_flow(standalone_screens)


async def test_one_request_at_a_time_on_standalone(standalone_screens):
    await one_request_at_a_time_flow(standalone_screens)


async def test_cancel_a_request_on_standalone(standalone_screens):
    await cancel_a_request_flow(standalone_screens)


async def test_cancel_after_the_owner_decided_on_standalone(standalone_screens):
    await cancel_after_the_owner_decided_flow(standalone_screens)


async def test_an_old_send_after_a_cancel_creates_nothing_on_standalone(standalone_screens):
    await an_old_send_after_a_cancel_creates_nothing_flow(standalone_screens)


async def test_a_send_no_amount_can_pass_goes_to_the_section_on_standalone(standalone_screens):
    await a_send_no_amount_can_pass_goes_to_the_section_flow(standalone_screens)


async def test_an_old_cancel_button_leaves_the_next_request_on_standalone(standalone_screens):
    await an_old_cancel_button_leaves_the_next_request_flow(standalone_screens)
