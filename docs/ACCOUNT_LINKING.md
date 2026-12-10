# Account linking

## What users send
Only **MT4/MT5 trading credentials**: account number, **exact** server name, trading password.
Never: Exness Personal Area password, main Deriv password, withdrawal credentials, PINs or OTP codes. The bot says this at every step.

* **Exness:** use the trading account's login, its server (real/demo differ) and the *trading password* (not the Personal Area password).
* **Deriv:** use the dedicated *Deriv MT5* login ID, the MT5 server and the MT5 password (different from the main Deriv login). Deriv offers MT5 only in this platform's broker list.

## Flow (code: `app/bot/user_screens.py`, `app/bot/dispatcher.py`, `app/accounts/service.py`)
1. Platform → broker.
2. The allocator **reserves a terminal slot first**. If no VPS has capacity the user gets *"YOUR ACCOUNT CONNECTION IS PENDING"*, a `pending_connections` row is stored
   (user, platform, broker — **no credentials**) and the bot does **not** ask for any password. When capacity appears the user is notified and continues.
3. Account number → server → password. **Each message is deleted immediately**, before the bot replies. If Telegram refuses the deletion the user is
   told so explicitly and asked to delete the message manually; the bot never claims deletion succeeded.
4. Intermediate values (login/server) wait in the conversation state **encrypted**; the password is never held in state. On the last step the credentials are
   encrypted with AES-256-GCM (record id as associated data) and stored in `encrypted_credentials`.
5. The assigned VPS fetches them over signed HTTPS (`/api/agent/credentials`, only for terminals assigned to that VPS), writes a one-shot startup config for the terminal and
   deletes it as soon as the Expert Advisor has handshaken. The password is never written to logs.
6. Only after the terminal is logged in **and** account data (balance, equity, demo flag, margin mode) has been read does the bot send *ACCOUNT CONNECTED SUCCESSFULLY*.
7. Wrong credentials → *ACCOUNT CONNECTION FAILED*, credentials erased, slot released.

## Disclosures shown to users
Telegram message deletion is **not guaranteed secure erasure** (see the Terms screen). Users are advised to use a trading password they can change, and to
change it after disconnecting.

## Disconnecting
*Disconnect Account* revokes and blanks the stored ciphertext, cancels queued commands, asks the VPS to stop the terminal and wipe its folder, and releases the slot.
Open positions are **not** closed (the user is warned and can close them first).

## Account types
* MT5 **hedging** accounts allow independent positions. **Netting** accounts merge positions per symbol: multi-entry strategies (Momentum Scalping, staged Breakout) are
  blocked or reduced to one position. Detected from the terminal, never assumed.
* Demo/real is read from the terminal. In `TRADING_MODE=demo`, real accounts cannot trade.

## Future authentication methods
Credentials are one opaque encrypted JSON blob per account plus a `platform/broker` descriptor, and brokers are rows in the `brokers` table, so another method
(e.g. investor-password read-only, broker API tokens) can be added by extending `accounts/service.py` and the agent's launcher without changing the user-facing account screens.
