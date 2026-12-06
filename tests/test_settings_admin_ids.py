"""The old /settings form and the admin IDs (review of 9223f0c, row 3.7)."""

import pytest
from werkzeug.datastructures import MultiDict

from shop_bot.core.exceptions import ServiceError
from shop_bot.services.settings import save_settings


@pytest.mark.parametrize("value", ["101 102", "101, -5", "0", "101, abc", "1_000"])
def test_the_form_refuses_admin_ids_that_are_not_positive_numbers_with_commas(value):
    with pytest.raises(ServiceError) as caught:
        save_settings(MultiDict({"admin_telegram_id": value}))
    assert "через запятую" in str(caught.value) and value not in str(caught.value)
