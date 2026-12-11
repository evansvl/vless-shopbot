"""Общая русская инструкция и FAQ для обоих интерфейсов."""

from vless_shopbot_infrastructure.instance_config import configured_instance

CONNECTION_NOTICE = (
    "Можно делиться подпиской с друзьями и семьёй. Не передавайте её людям, "
    "в законном использовании которых не уверены. Использование, запрещённое "
    "Пользовательским соглашением, может привести к деактивации подписки."
)


def help_center(settings, custom_content, discounts=None, periods=None):
    instance = configured_instance(settings)
    configured_messages = custom_content.get("messages")
    messages = configured_messages if isinstance(configured_messages, dict) else {}

    def message(key, fallback):
        value = messages.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else fallback

    discounts = discounts or {}
    period_discounts = "; ".join(
        f"{p['months']} мес. — {p['discount_percent']}%"
        for p in (periods or [])
        if p.get("discount_percent") is not None
    )
    period_copy = (
        f"Скидки за срок на тариф: {period_discounts}. "
        if period_discounts
        else "Текущие скидки за срок показаны перед оплатой. "
    )
    referral_percent = discounts.get("referral_percent")
    referral_copy = (
        f"Вознаграждение — {referral_percent}% подтверждённых внешних платежей приглашённых за сервис после скидок и бонусов, без транзитной комиссии. "
        if referral_percent is not None
        else "Условия вознаграждения уточняются владельцем сервиса. "
    )
    faq = [
        {
            "id": "purchase",
            "title": "Покупка на сайте",
            "body": "На сайте войдите в аккаунт, выберите тариф и срок, затем проверьте сумму перед оплатой. Подписки и платежи общие для сайта и бота.",
        },
        {
            "id": "recurring",
            "title": "Автопродление",
            "body": "Автопродление доступно только при отдельном банковском согласии и разрешении платёжного провайдера. "
            + period_copy
            + "Дополнительные устройства оплачиваются отдельно без скидки. Существующее автопродление можно отключить в подписке.",
        },
        {
            "id": "one_click",
            "title": "Оплата в один клик",
            "body": "Для привязанного банковского способа нужна хотя бы одна покупка с отдельным согласием на автопродление и поддержка такой возможности банком и провайдером. Согласие относится к выбранной подписке. Оплата в один клик для всего аккаунта сейчас недоступна; покупка сама по себе её не включает. Для разовой оплаты откройте заказ и используйте предложенный провайдером способ.",
        },
        {
            "id": "promos",
            "title": "Промокоды и скидки",
            "body": "Активируйте промокод кнопкой «Промокод» в главном меню. Он учитывается в текущем платеже по своим условиям. Каналы с актуальными кодами перечислены ниже, если их указал владелец; итоговая скидка показана перед оплатой. "
            + period_copy
            + "При автопродлении скидка применяется только по подтверждённым условиям банковского согласия.",
        },
        {
            "id": "referrals",
            "title": "Реферальная программа",
            "body": "В разделе «Бонусы» и профиле находится личная ссылка приглашения, баланс и начисления. "
            + referral_copy
            + "Точные условия и применение бонусов показаны перед оплатой.",
        },
    ]
    for item in faq:
        item["body"] = message("faq_" + item["id"], item["body"])

    configured_faq = custom_content.get("faq")
    custom_faq = list(configured_faq) if isinstance(configured_faq, list) else []
    for identifier, title in (("shop_about", "О проекте"), ("shop_support", "Поддержка")):
        body = message("about_text" if identifier == "shop_about" else "support_text", "")
        if not body:
            continue
        custom_faq = [item for item in custom_faq if item.get("id") != identifier]
        custom_faq.append(
            {
                "id": identifier,
                "question": title,
                "answer": [
                    {
                        "type": "paragraph",
                        "children": [{"type": "text", "text": body.strip()}],
                    }
                ],
            }
        )

    return {
        "connection_instructions": (
            f"1. {instance.terminology.client_installation_step}\n"
            "2. Откройте или скопируйте личную ссылку подписки и импортируйте её в клиент.\n"
            "3. Выберите локацию и подключитесь."
        ),
        "support_url": getattr(settings, "support_url", None),
        "dashboard_url": getattr(settings, "dashboard_url", None),
        "promo_channels": custom_content.get("promo_channels", []),
        "faq": faq,
        "custom_faq": custom_faq,
        "messages": {
            "welcome": message("bot_welcome_message", instance.terminology.welcome_body),
            "legal": message(
                "bot_legal_message",
                "Перед использованием сервиса ознакомьтесь с Пользовательским соглашением и Политикой конфиденциальности."
                "\n\nНажимая «Принять», вы подтверждаете согласие с указанными документами."
                "\n\nДействующие подписки: /subscriptions. Помощь: /help.",
            ),
            "faq_intro": message(
                "bot_faq_intro", "Документы, поддержка и ответы на частые вопросы. Выберите тему."
            ),
        },
        "custom_connection_steps": custom_content.get("how_to_connect", []),
    }
