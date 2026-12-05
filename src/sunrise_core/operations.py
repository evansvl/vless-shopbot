"""Переехал в `vless_shopbot_core.operations` (план 3.5, строка 1.1).

Старое имя остаётся для прежних импортов: это тот же модуль, а не копия.
"""

import sys

from vless_shopbot_core import operations

sys.modules[__name__] = operations
