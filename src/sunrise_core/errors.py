from vless_shopbot_core.errors import DomainError

__all__ = ["DomainError", "missing"]


def missing():
    return DomainError("not_found", "Страница не найдена.", 404, next_action="back")
