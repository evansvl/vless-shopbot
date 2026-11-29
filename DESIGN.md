# User cabinet and Telegram Mini App

## Reference and scope

Reference: [BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot](https://github.com/BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot). The reference repository separates customer pages such as the dashboard, subscriptions, purchase and profile from `/admin/*` routes. This project adopts the customer-facing workflow and Telegram Web App behavior; its existing VLESS Shop admin panel remains its own interface.

The reference's authenticated pages are client-rendered, so the public repository is used to inspect its route structure and interaction patterns rather than claim pixel-level parity with a live account. The implementation here uses the existing Flask service and account/payment domain instead of adding a second frontend runtime.

## Customer experience

- `/cabinet` is the web cabinet and Telegram Mini App entry point. The bot opens it with Telegram's `web_app` button; Telegram `initData` is verified server-side.
- The same page supports a normal mobile browser. It starts a short-lived deep-link sign-in, binds the browser to an HttpOnly cookie, and requires the Telegram user to confirm a matching code in the bot.
- After sign-in, the cabinet groups account summary, subscriptions, purchase/renewal, payment history, bonuses and referrals, support/instructions, QR codes, connected devices and access rotation into customer tabs.
- Public offer and privacy pages are rendered from validated rich-text nodes. The admin editor is separate from the customer cabinet and from the rest of the admin tools.

## Visual tokens

| Token | Value | Use |
| --- | --- | --- |
| Ink | `#17243a` | Main labels and headings |
| Muted | `#718099` | Supporting text |
| Canvas | `#f4f7fb` | Page background |
| Line | `#e8edf4` | Borders and separators |
| Blue | `#3975e8` | Primary actions and active states |
| Green | `#218b69` | Active subscription states |
| Amber | `#a76a1c` | Draft and attention states |
| Radius | `18px` | Main cards |

Typography follows the platform UI stack (`Inter`, system sans-serif). Cards use a white surface, thin cool-gray border and subtle shadow. The customer navigation is a horizontally scrollable chip row; desktop content is centered at 1180px, while mobile content switches to compact spacing and uses the safe-area inset for bottom padding.

## Component and content rules

- Keep the customer navigation and task text short enough for a phone viewport; allow long subscription identifiers and legal text to wrap.
- Use the same account session and CSRF guard for cabinet actions; do not put administrator functions in customer navigation.
- Legal content accepts structured headings, paragraphs, lists, quotes, links and tables. Raw HTML is never stored or rendered. Every link must use HTTPS.
- Current legal copy is visibly marked as a test placeholder until an administrator replaces it and publishes a new version.
