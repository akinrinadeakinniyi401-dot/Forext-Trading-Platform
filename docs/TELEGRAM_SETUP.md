# Telegram setup (reference)

Step-by-step with screenshots-in-words is in `BEGINNER_SETUP_GUIDE.md`, Guide A. Summary:

1. `@BotFather` → `/newbot` → name → username ending in `bot` → copy the token → `TELEGRAM_BOT_TOKEN`.
2. Get your numeric ID from a "get my ID" bot → `ADMIN_TELEGRAM_ID`. **Only this ID can use admin commands.** It is read from the environment, never hard-coded.
3. Webhook: the app registers `https://<your-service>/telegram/webhook` automatically (using `RENDER_EXTERNAL_URL` or `PUBLIC_BASE_URL`) with a
   secret header derived from your bot token (or `TELEGRAM_WEBHOOK_SECRET` if you set one). Requests without the header are rejected (403).
   Registration is retried every 10 minutes by a managed loop.
4. Local development without a public URL: leave `PUBLIC_BASE_URL` empty and the app uses long polling instead.

Bot rules enforced in code
* Only **private chats** are served; groups are ignored.
* Per-user rate limit (about 20 messages / 10 s).
* Banned users are ignored.
* Terms and risk disclosure must be accepted before any feature.

Admin commands: `/admin /users /accounts /servers /pending /strategies /trading_status /system_health /alerts`.
User commands: `/start /menu /help /cancel`.
