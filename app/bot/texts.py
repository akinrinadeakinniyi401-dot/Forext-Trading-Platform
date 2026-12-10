"""User-facing texts."""
WELCOME = ("WELCOME TO AUTOMATED TRADING\n\nConnect your MT4 or MT5 account and let the automated trading engine "
           "manage your positions.")

TERMS_VERSION = "1.0"
TERMS = (
    "TERMS AND RISK DISCLOSURE\n\n"
    "Please read carefully and accept to continue:\n\n"
    "• Automated trading involves significant financial risk and you can lose some or all of your funds.\n"
    "• Past performance does not guarantee future results. No profit is promised or implied.\n"
    "• Execution can be affected by broker conditions, spreads, slippage, requotes and outages.\n"
    "• You authorise this platform to place, modify and close trades on the trading accounts you connect.\n"
    "• You remain fully responsible for your trading account, its funding and any losses.\n"
    "• Only MT4/MT5 trading credentials are requested (never your main broker/Personal Area password and "
    "never withdrawal credentials). Credentials are stored encrypted and used only to operate your terminal.\n"
    "• The bot deletes credential messages immediately, but Telegram message deletion is NOT guaranteed secure "
    "erasure (copies may exist on Telegram's servers or your devices). Consider using a dedicated trading "
    "password you can change at any time, and change it after disconnecting.\n"
    "• You can pause trading, close positions, or disconnect your account at any time.\n"
    "• The service is currently in {mode} mode."
)

HELP = ("HELP AND SUPPORT\n\n"
        "• Connect Trading Account: link an MT4/MT5 account (trading password only).\n"
        "• Pause Trading stops NEW trades. It does not close positions. Closing positions is a separate action.\n"
        "• Every trade is opened with a Stop Loss placed at your broker.\n"
        "• If something looks wrong use Pause Trading, then contact the administrator.\n\n"
        "Never share your passwords with anyone claiming to be support.")

PENDING = ("YOUR ACCOUNT CONNECTION IS PENDING\n\nWe are currently preparing additional trading capacity.\n\n"
           "Your account has not yet been connected.\n\nYou will receive a notification when a trading slot becomes available. "
           "Do not send any passwords yet.")

LINK_INSTRUCTIONS = (
    "ACCOUNT LINKING — {broker} {platform}\n\n{credential_hint}\n\n{server_hint}\n\n"
    "How it works: I will ask for (1) account number, (2) exact server name, (3) trading password. "
    "Each message you send is deleted immediately. Telegram deletion is not guaranteed secure erasure, so use a "
    "trading password you are comfortable changing afterwards.\n\nStep 1 of 3 — send your account number:")
