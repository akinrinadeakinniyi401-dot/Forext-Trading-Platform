import base64
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "windows_agent"))

os.environ.update({
    "ADMIN_TELEGRAM_ID": "111", "TELEGRAM_BOT_TOKEN": "123456:" + "A" * 35,
    "MASTER_ENCRYPTION_KEY": base64.urlsafe_b64encode(b"k" * 32).decode(),
    "VPS_AGENT_SIGNING_SECRET": "test-signing-secret", "ENROLLMENT_TOKEN_SECRET": "test-enroll-secret",
    "TRADING_MODE": "demo", "DISABLE_BACKGROUND_TASKS": "true", "ENVIRONMENT": "test",
})

from app.core.config import reset_settings_cache  # noqa: E402
from app.database import session as dbs  # noqa: E402
from app.database.models import Base  # noqa: E402


class FakeTelegram:
    def __init__(self):
        self.sent, self.edits, self.deleted, self.callbacks = [], [], [], []
        self.delete_ok = True
        self.order = []          # sequence of ("delete"|"send", ...) to assert ordering

    async def send_message(self, chat_id, text, buttons=None, parse_mode=None):
        self.sent.append((chat_id, text, buttons))
        self.order.append(("send", chat_id, text))
        return len(self.sent)

    async def edit_message(self, chat_id, message_id, text, buttons=None):
        self.edits.append((chat_id, message_id, text, buttons))
        self.order.append(("edit", chat_id, text))

    async def delete_message(self, chat_id, message_id):
        self.order.append(("delete", chat_id, message_id))
        if self.delete_ok:
            self.deleted.append((chat_id, message_id))
        return self.delete_ok

    async def answer_callback(self, *a, **k):
        pass

    async def set_webhook(self, *a, **k):
        pass

    async def set_commands(self, commands, chat_id=None):
        self.commands = getattr(self, "commands", [])
        self.commands.append((chat_id, [c for c, _ in commands]))

    async def aclose(self):
        pass

    def texts(self, chat_id=None):
        return [t for c, t, _ in self.sent if chat_id is None or c == chat_id] + [e[2] for e in self.edits if chat_id is None or e[0] == chat_id]


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    reset_settings_cache()
    engine = dbs.init_engine(str(tmp_path / "test.db"))
    Base.metadata.create_all(engine)
    from app.brokers.registry import seed_brokers
    from app.strategies.registry import sync_registry
    dbs.run_sync(lambda s: (seed_brokers(s), sync_registry(s)))
    yield
    engine.dispose()
    reset_settings_cache()


@pytest.fixture(autouse=True)
def reset_process_state():
    from app.bot import dispatcher
    from app.analysis.market_cache import cache
    dispatcher._hits.clear()
    from app.api.security import agent_auth
    agent_auth._ip_hits.clear()
    agent_auth._nonces._seen.clear()
    cache.__init__()
    yield


@pytest.fixture
def tg():
    from app.telegram.client import set_telegram
    fake = FakeTelegram()
    set_telegram(fake)
    return fake


@pytest.fixture
def run():
    """Run a function in a write transaction."""
    return dbs.run_sync
