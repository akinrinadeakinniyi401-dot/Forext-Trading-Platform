"""Windows service wrapper (pywin32). Installed by scripts/install_vps.ps1."""
import sys
import threading

import servicemanager
import win32event
import win32service
import win32serviceutil

sys.path.insert(0, __file__.rsplit("\\service\\", 1)[0])
from agent.config import AgentConfig  # noqa: E402
from agent.client import BackendClient  # noqa: E402
from agent.main import Agent, setup_logging  # noqa: E402


class TradingAgentService(win32serviceutil.ServiceFramework):
    _svc_name_ = "TradingAgent"
    _svc_display_name_ = "Trading Platform VPS Agent"
    _svc_description_ = "Runs isolated MetaTrader terminals and talks to the trading platform backend over HTTPS."

    def __init__(self, args):
        super().__init__(args)
        self._evt = win32event.CreateEvent(None, 0, 0, None)
        self._agent = None

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        if self._agent:
            self._agent.stop()
        win32event.SetEvent(self._evt)

    def SvcDoRun(self):
        servicemanager.LogMsg(servicemanager.EVENTLOG_INFORMATION_TYPE, servicemanager.PYS_SERVICE_STARTED, (self._svc_name_, ""))
        setup_logging()
        cfg = AgentConfig.load()
        self._agent = Agent(cfg, BackendClient(cfg.backend_url, cfg.server_id, cfg.agent_secret, cfg.request_timeout))
        t = threading.Thread(target=self._agent.run_forever, daemon=True)
        t.start()
        win32event.WaitForSingleObject(self._evt, win32event.INFINITE)
        t.join(timeout=20)


if __name__ == "__main__":
    win32serviceutil.HandleCommandLine(TradingAgentService)
