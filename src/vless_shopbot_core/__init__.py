"""Ядро vless-shopbot: сценарии, модели и порты, общие для standalone и hosted.

Ядро не знает, в каком режиме работает: всё, что отличается, стоит за портами (`ports`),
данные между ними ходят в моделях (`models`), ошибки описаны в `errors`. Ядро не импортирует
Flask, SQLAlchemy, Redis, HTTP-клиенты и пакеты standalone (план 3.1, 5.3).
"""

# Version of the port contract (plan 9.1): the major number grows with an incompatible change
# of a port, the minor one with a compatible addition. botgate pins the exact tag.
PORTS_VERSION = "1.0"
