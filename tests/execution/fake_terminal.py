"""A simulated MetaTrader terminal + Expert Advisor speaking the same file-bridge protocol as the real MQL EAs."""
import os
import threading
import time
from pathlib import Path

import pandas as pd


class FakeEA(threading.Thread):
    def __init__(self, files_dir: Path, login: str, password: str, accept_password: str = None, connected=True,
                 ea_version: str = "1.1.0", data_path: str = None, chart_symbol: str = "EURUSD", write_status: bool = True, demo: bool = True):
        super().__init__(daemon=True)
        self.files_dir = Path(files_dir)
        self.demo = demo
        self.ea_version, self.chart_symbol, self.write_status = ea_version, chart_symbol, write_status
        # real MT5 reports the DATA folder (parent of MQL5/Files)
        self.data_path = data_path if data_path is not None else str(self.files_dir.parent.parent)
        self.dir = Path(files_dir) / "bridge"
        for d in ("in", "out", "done"):
            (self.dir / d).mkdir(parents=True, exist_ok=True)
        self.login = login if (accept_password is None or password == accept_password) else "0"
        self.connected = connected
        self.positions: dict[str, dict] = {}
        self.history: list[dict] = []
        self.next_ticket = 9000
        self.orders_sent = 0                    # real "broker" order count (to prove no duplicates)
        self.mute = False                       # simulate EA hang (no responses)
        self.rates: dict[str, list] = {}
        self.price = 1.1000
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def _status(self):
        if self.write_status:
            (self.dir / "status.txt").write_text(f"ea_version={self.ea_version}\nstate=running\ndata_path={self.data_path}\nsymbol={self.chart_symbol}\n"
                                                 f"login={self.login}\nconnected={'1' if self.connected else '0'}\ntrade_allowed=1\n")

    def run(self):
        self._status()
        last = time.time()
        while not self._stop.is_set():
            if time.time() - last > 0.3:
                self._status()
                last = time.time()
            for f in sorted((self.dir / "in").glob("*.cmd")):
                if self.mute:
                    continue
                try:
                    req = dict(line.split("=", 1) for line in f.read_text().splitlines() if "=" in line)
                except OSError:
                    continue
                out = self.handle(req)
                (self.dir / "out" / f"{req['id']}.res").write_text(out + "#END\n")
                f.unlink()
            time.sleep(0.01)

    # -- protocol
    def handle(self, r):
        op, cid = r["op"], r.get("cmd_id", "")
        idem = op in ("OPEN", "MODIFY", "CLOSE") and cid
        done = self.dir / "done" / f"{cid}.res"
        if idem and done.exists():
            return done.read_text() + "replayed=1\n"
        out = getattr(self, "op_" + op.lower())(r)
        if idem:
            done.write_text(out)
        return out

    def op_ping(self, r):
        return (f"status=OK\nlogin={self.login}\nconnected={'1' if self.connected else '0'}\ntrade_allowed=1\nserver=Exness-Trial\n"
                f"ea_version={self.ea_version}\ndata_path={self.data_path}\nchart_symbol={self.chart_symbol}\n")

    def op_account(self, r):
        eq = 1000 + sum(p["profit"] for p in self.positions.values())
        return (f"status=OK\nlogin={self.login}\nserver=Exness-Trial\nbalance=1000\nequity={eq}\nmargin=5\nfree_margin={eq-5}\ncurrency=USD\n"
                f"leverage=500\nis_demo={1 if self.demo else 0}\nmargin_mode=HEDGING\ntrade_allowed=1\n")

    def op_positions(self, r):
        rows = "".join("R|" + "|".join(str(p[k]) for k in ("ticket", "symbol", "dir", "volume", "price", "sl", "tp", "time", "profit", "swap", "comm", "magic", "comment")) + "\n"
                       for p in self.positions.values())
        return "status=OK\n" + rows

    def op_history(self, r):
        rows = "".join("R|" + "|".join(str(h[k]) for k in ("ticket", "symbol", "dir", "volume", "open", "close", "otime", "ctime", "profit", "swap", "comm", "magic", "comment")) + "\n" for h in self.history)
        return "status=OK\n" + rows

    def op_symbols(self, r):
        return "status=OK\nR|EURUSD|5|0.00001|0.00001|1.0|100000|0.01|100|0.01|10|1000|1\n"

    op_spec = op_symbols

    def op_rates(self, r):
        rows = self.rates.get(f"{r['symbol']}|{r['tf']}", [])
        return "status=OK\n" + "".join("R|" + "|".join(str(x) for x in row) + "\n" for row in rows)

    def op_ticks(self, r):
        return "status=OK\n" + "".join(f"R|{s}|{self.price-0.00004}|{self.price+0.00004}\n" for s in r["symbols"].split(","))

    def op_open(self, r):
        if float(r.get("sl", 0)) <= 0:
            return "status=ERR\nerror=refusing to open a position without Stop Loss\nretcode=0\n"
        for p in self.positions.values():           # EA-side duplicate guard by comment
            if p["comment"] == r["comment"]:
                return f"status=OK\nreplayed=1\nticket={p['ticket']}\nprice={p['price']}\nvolume={p['volume']}\nsl={p['sl']}\ntp={p['tp']}\ndeal=0\n"
        self.orders_sent += 1
        t = str(self.next_ticket)
        self.next_ticket += 1
        self.positions[t] = {"ticket": t, "symbol": r["symbol"], "dir": r["dir"], "volume": float(r["volume"]), "price": self.price, "sl": float(r["sl"]),
                             "tp": float(r.get("tp", 0)), "time": int(time.time()), "profit": 1.5, "swap": 0, "comm": 0, "magic": r["magic"], "comment": r["comment"]}
        return f"status=OK\ndeal={t}1\nticket={t}\nprice={self.price}\nvolume={r['volume']}\nsl={r['sl']}\ntp={r.get('tp', 0)}\n"

    def op_modify(self, r):
        p = self.positions.get(r["ticket"])
        if not p:
            return "status=ERR\nerror=position not found\nretcode=0\n"
        if r.get("sl"):
            p["sl"] = float(r["sl"])
        return f"status=OK\nticket={p['ticket']}\nprice={p['price']}\nvolume={p['volume']}\nsl={p['sl']}\ntp={p['tp']}\n"

    def op_close(self, r):
        p = self.positions.pop(r["ticket"], None)
        if not p:
            return "status=ERR\nerror=position not found\nretcode=0\n"
        self.history.append({"ticket": p["ticket"], "symbol": p["symbol"], "dir": p["dir"], "volume": p["volume"], "open": p["price"], "close": self.price,
                             "otime": p["time"], "ctime": int(time.time()), "profit": p["profit"], "swap": 0, "comm": 0, "magic": p["magic"], "comment": p["comment"]})
        return f"status=OK\nticket={p['ticket']}\ndeal=77\nprice={self.price}\nvolume={p['volume']}\n"

    def op_lookup(self, r):
        for p in self.positions.values():
            if p["comment"] == r["comment"]:
                return f"status=OK\nfound=1\nticket={p['ticket']}\nprice={p['price']}\nvolume={p['volume']}\ndeal=0\n"
        return "status=OK\nfound=0\n"


class FakeLauncher:
    """Replaces subprocess launch: parses the startup config like the real terminal and starts a FakeEA.

    attach_symbols: None = the EA attaches whatever the startup chart symbol is; a set = it attaches ONLY if [StartUp] Symbol is in the set
    (this reproduces a chart that cannot open because the symbol does not exist on the broker, e.g. EURUSD vs EURUSDm).
    """
    def __init__(self, accept_password=None, journal_text=None, attach_symbols=None, ea_version="1.1.0", ea_data_path=None,
                 exit_code=None, write_status=True, mute=False, **ea_kw):
        self.mute = mute
        self.journal_text = journal_text           # what the "terminal" writes to its journal after launch (UTF-16 like MT5)
        self.attach_symbols, self.ea_version, self.ea_data_path = attach_symbols, ea_version, ea_data_path
        self.exit_code, self.write_status = exit_code, write_status
        self.eas: dict[str, FakeEA] = {}
        self.launched = []
        self.launch_symbols = []
        self.configs = []
        self.accept_password = accept_password
        self.ea_kw = ea_kw

    def __call__(self, cmd, cwd):
        cfg = next(a for a in cmd if a.startswith("/config:"))[len("/config:"):]
        text = Path(cfg).read_text()
        self.configs.append(text)
        ini = dict(l.split("=", 1) for l in text.splitlines() if "=" in l)
        self.launched.append(cmd)
        self.launch_symbols.append(ini.get("Symbol"))
        if self.exit_code is not None:
            return _Proc(exit_code=self.exit_code)
        files = Path(cwd) / "MQL5" / "Files"
        if self.journal_text:
            logs = Path(cwd) / "Logs"
            logs.mkdir(parents=True, exist_ok=True)
            (logs / "20261212.log").write_bytes(b"\xff\xfe" + self.journal_text.format(login=ini["Login"], server=ini["Server"]).encode("utf-16-le"))
        attaches = self.attach_symbols is None or ini.get("Symbol") in self.attach_symbols
        ea = None
        if attaches:
            mql = Path(cwd) / "MQL5" / "Logs"
            mql.mkdir(parents=True, exist_ok=True)
            (mql / "20261212.log").write_bytes(b"\xff\xfe" + (f"FEA init ok version={self.ea_version} data_path={cwd} symbol={ini.get('Symbol')}\r\n"
                                                              f"ForexExecutionAgent ({ini.get('Symbol')},M1) loaded successfully\r\n").encode("utf-16-le"))
            ea = FakeEA(files, ini["Login"], ini["Password"], self.accept_password, ea_version=self.ea_version, data_path=self.ea_data_path,
                        chart_symbol=ini.get("Symbol") or "EURUSD", write_status=self.write_status, **self.ea_kw)
            ea.mute = self.mute
            ea.start()
            self.eas[Path(cwd).name] = ea
        return _Proc(ea=ea)

    def stop_all(self):
        for e in self.eas.values():
            e.stop()


class _Proc:
    def __init__(self, ea=None, exit_code=None):
        self.alive = exit_code is None
        self.code = exit_code
        self.ea = ea
        self.pid = 4242

    def poll(self):
        return None if self.alive else (self.code if self.code is not None else 0)

    def terminate(self):
        self.alive = False
        if self.ea:
            self.ea.stop()

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminate()
