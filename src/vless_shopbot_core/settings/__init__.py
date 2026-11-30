"""Settings schema of the shop and the form built from it (plan 5.2-5.6, spec 8.4).

- `schema`: pydantic models; `ShopSettings` is shared, `InstallSettings` is standalone only.
- `meta`: form hints of every leaf field (label, help, group, order, widget, mode, wizard step).
- `forms`: `describe()` builds `SettingsForm` for the standalone screen and the cabinet.
- `validation`: pydantic errors as `FieldError`, `apply_patch()` for a form save.
- `wizard`: steps of the standalone setup wizard.

No I/O here: network checks and storage live in the implementations.
"""

from .forms import FormField, FormGroup, SettingsForm, describe
from .meta import CHOICE_LABELS, GROUPS, Choice, Group, Leaf, Ui, leaves
from .schema import (
    SCHEMA_VERSION,
    AppearanceSettings,
    BalanceSettings,
    BrandSettings,
    ChannelSettings,
    DocumentsSettings,
    InstallSettings,
    InstructionsSettings,
    MenuSettings,
    PaymentSettings,
    ReferralSettings,
    ReminderSettings,
    ShopSettings,
    StandaloneSettings,
    SupportSettings,
    TextsSettings,
    TrialSettings,
    WithdrawalMinimums,
    WithdrawalSettings,
)
from .validation import apply_patch, field_errors, load_stored
from .wizard import WIZARD_STEPS, WizardStep, first_open_step, missing_required

__all__ = [
    "CHOICE_LABELS",
    "GROUPS",
    "SCHEMA_VERSION",
    "WIZARD_STEPS",
    "AppearanceSettings",
    "BalanceSettings",
    "BrandSettings",
    "ChannelSettings",
    "Choice",
    "DocumentsSettings",
    "FormField",
    "FormGroup",
    "Group",
    "InstallSettings",
    "InstructionsSettings",
    "Leaf",
    "MenuSettings",
    "PaymentSettings",
    "ReferralSettings",
    "ReminderSettings",
    "SettingsForm",
    "ShopSettings",
    "StandaloneSettings",
    "SupportSettings",
    "TextsSettings",
    "TrialSettings",
    "Ui",
    "WithdrawalMinimums",
    "WithdrawalSettings",
    "WizardStep",
    "apply_patch",
    "describe",
    "field_errors",
    "first_open_step",
    "leaves",
    "load_stored",
    "missing_required",
]
