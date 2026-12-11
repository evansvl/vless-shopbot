"""A Telegram message with formatting as shared content nodes (row 3.7), from the shipap bot.

`telegram_content` is the shipap bot's `admin_flow.telegram_content`: UTF-16 entity ranges become
the shared, validated content tree, emoji and custom emoji kept. Only https links pass.
"""

from __future__ import annotations

from typing import Any

from vless_shopbot_core.content import validate_content
from vless_shopbot_core.telegram_content import safe_url

MAX_TEXT = 3500
_KINDS = frozenset(
    {"bold", "italic", "underline", "code", "pre", "text_link", "custom_emoji", "blockquote"}
)


def _kind(entity: Any) -> str:
    kind = str(entity.type)
    return kind.split(".")[-1].lower() if kind.startswith("MessageEntityType.") else kind


def telegram_content(message: Any) -> list[dict[str, Any]]:
    """The nodes of a text or a caption; `ValueError` with a message for the owner."""
    text = message.text or getattr(message, "caption", None) or ""
    if not text.strip() or len(text) > MAX_TEXT:
        raise ValueError(f"Введите текст сообщения: от 1 до {MAX_TEXT} символов.")
    raw = text.encode("utf-16-le")
    source = message.entities if message.text else getattr(message, "caption_entities", None)
    entities = []
    for entity in source or []:
        kind = _kind(entity)
        if kind in _KINDS:
            begin, end = entity.offset * 2, (entity.offset + entity.length) * 2
            if not 0 <= begin < end <= len(raw):
                raise ValueError("Не удалось прочитать форматирование сообщения.")
            entities.append((begin, end, kind, entity))

    def nodes(begin: int, end: int, remaining: list, depth: int = 0) -> list[dict[str, Any]]:
        if depth > 7:
            raise ValueError("Слишком сложное форматирование.")
        result, position = [], begin
        selected = sorted(
            (item for item in remaining if begin <= item[0] and item[1] <= end),
            key=lambda item: (item[0], -item[1]),
        )
        for start, stop, kind, entity in selected:
            if start < position:
                continue
            if start > position:
                result.append({"type": "text", "text": raw[position:start].decode("utf-16-le")})
            own = (start, stop, kind, entity)
            children = nodes(
                start,
                stop,
                [item for item in selected if item is not own and item != own],
                depth + 1,
            )
            if kind == "custom_emoji":
                result.append(
                    {
                        "type": "emoji",
                        "id": str(entity.custom_emoji_id),
                        "fallback": raw[start:stop].decode("utf-16-le"),
                        "label": "Эмодзи",
                    }
                )
            elif kind == "text_link":
                if not safe_url(entity.url) or not entity.url.startswith("https://"):
                    raise ValueError("В сообщении разрешены только HTTPS-ссылки.")
                result.append({"type": "link", "href": entity.url, "children": children})
            else:
                result.append(
                    {
                        "type": {"pre": "code", "blockquote": "quote"}.get(kind, kind),
                        "children": children,
                    }
                )
            position = stop
        if position < end:
            result.append({"type": "text", "text": raw[position:end].decode("utf-16-le")})
        return result

    return validate_content([{"type": "paragraph", "children": nodes(0, len(raw), entities)}])
