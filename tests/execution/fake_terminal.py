"""A simulated MetaTrader terminal + Expert Advisor speaking the same file-bridge protocol as the real MQL EAs."""
import os
import threading
import time
from pathlib import Path

import pandas as pd


class FakeEA(threading.Thread):
    """Python model of the EA's bridge behaviour. ``legacy=False`` mirrors mt5/ForexExecutionAgent.mq5 (1.2.0) step by step;
    ``legacy=True`` mirrors the 1.1.0 behaviour (text-mode EXCLUSIVE open, response named from parsed contents, no name
    normalisation, no logging). Fault injection reproduces conditions of a real Windows VPS:
      lock_forever   another process (antivirus/indexer) keeps a handle on every request file: an EXCLUSIVE open fails, a SHARED open works
      enum_mode      "ok" | "broken" (FileFindFirst returns INVALID_HANDLE) | "prefixed" (FileFindFirst returns 'bridge\\in\\<name>')
      mute           the EA never services the bridge (but still writes status.txt)
    The model validates the protocol and the Python bridge; it cannot prove MetaTrader's own file semantics (see docs)."""

    def __init__(self, files_dir: Path, login: str, password: str, accept_password: str = None, connected=True,
                 ea_version: str = "1.2.0", data_path: str = None, chart_symbol: str = "EURUSD", write_status: bool = True, demo: bool = True,
                 legacy: bool = False, enum_mode: str = "ok", lock_forever: bool = False, portable: bool = True, fail_open: bool = False):
        super().__init__(daemon=True)
        self.files_dir = Path(files_dir)
        self.demo = demo
        self.legacy, self.enum_mode, self.lock_forever, self.portable = legacy, enum_mode, lock_forever, portable
        self.fail_open = fail_open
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
        self.find_err, self.found_count, self.open_fail_total, self.last_open_err, self.last_open_name = 0, 0, 0, 0, ""
        self.log_lines: list[str] = []
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    # -- ea log / status (bridge/ea_log.txt, bridge/status.txt)
    def flog(self, msg):
        if self.legacy:
            return
        self.log_lines.append(msg)
        with open(self.dir / "ea_log.txt", "ab") as fh:
            fh.write((time.strftime("%Y.%m.%d %H:%M:%S ") + msg + "\r\n").encode("utf-8"))

    def _status(self):
        if self.write_status:
            (self.dir / "status.txt").write_text(
                f"ea_version={self.ea_version}\nstate=running\ndata_path={self.data_path}\nsymbol={self.chart_symbol}\n"
                f"login={self.login}\nconnected={'1' if self.connected else '0'}\ntrade_allowed=1\nportable={'1' if self.portable else '0'}\n"
                f"find_err={self.find_err}\nfound_count={self.found_count}\nopen_fail_total={self.open_fail_total}\n")

    # -- filesystem semantics the EA depends on
    def _open_read(self, path: Path, shared: bool):
        """FileOpen(... FILE_READ ...). Without FILE_SHARE_* flags the open is exclusive and fails while any other handle exists."""
        if self.fail_open and path.suffix == ".cmd":
            return None, 5004
        if self.lock_forever and not shared:
            return None, 5004
        try:
            return path.read_bytes(), 0
        except OSError:
            return None, 5004

    def _find(self, pattern_ext: str):
        """FileFindFirst/FileFindNext over bridge/in. Returns (names, ok)."""
        if self.enum_mode == "broken":
            self.find_err = 4099
            return [], False
        names = sorted(f.name for f in (self.dir / "in").glob("*") if f.name.lower().endswith(pattern_ext))
        if self.enum_mode == "prefixed":
            names = ["bridge\\in\\" + n for n in names]
        self.find_err = 0 if names else 4099
        return names, True

    # -- the polling loop (OnTimer)
    def run(self):
        if not self.legacy:
            (self.dir / "ea_log.txt").write_bytes(b"")
            self.flog(f"init version={self.ea_version} data_path={self.data_path} portable={'1' if self.portable else '0'}")
        self._status()
        last = time.time()
        while not self._stop.is_set():
            if time.time() - last > 0.3:
                self._status()
                last = time.time()
            if not self.mute:
                self.process_requests()
                if not self.legacy:
                    self.process_probe()
            time.sleep(0.01)

    def process_requests(self):
        if self.legacy:
            names, _ = self._find(".cmd")
            for name in names:
                self.handle_legacy(name)
            return
        names, _ = self._find(".cmd")
        names = [n.replace("\\", "/").split("/")[-1] for n in names]               # BaseName(): tolerate a returned path prefix
        if (self.dir / "in" / "slot_0.cmd").exists() and "slot_0.cmd" not in names:  # FileIsExist(IN_DIR + SLOT_FILE)
            names.append("slot_0.cmd")
        self.found_count = len(names)
        for base in names[:20]:
            self.handle_request(base)

    def handle_legacy(self, name):
        """1.1.0: exclusive text open of 'bridge\\in\\' + name (no normalisation); response named from the parsed id; silent on failure."""
        raw, err = self._open_read(self.dir / "in" / name, shared=False)
        if raw is None:
            return
        req = dict(l.split("=", 1) for l in raw.decode("utf-8", "replace").splitlines() if "=" in l)
        out = self.handle(req)
        (self.dir / "out" / f"{req.get('id', '')}.res").write_text(out + "#END\n")
        try:
            (self.dir / "in" / name).unlink()
        except OSError:
            pass

    def handle_request(self, base):
        """1.2.0 HandleRequest(): shared binary read, response named from the FILE NAME, atomic write, req_id echo, everything logged."""
        stem = base[:-4]
        raw, err = self._open_read(self.dir / "in" / base, shared=True)
        if raw is None:
            self.open_fail_total += 1
            self.last_open_err, self.last_open_name = err, base
            self.flog(f"cannot open request {base} err={err} (retrying on the next poll)")
            return
        text = raw.decode("utf-8-sig", "replace")
        req = dict(l.rstrip("\r").split("=", 1) for l in text.split("\n") if "=" in l)
        rid = req.get("id") or stem
        self.flog(f"request file={base} bytes={len(text)} keys={len(req)} op={req.get('op')} id={rid}")
        out = self.handle(req)
        tmp = self.dir / "out" / f"{stem}.res.tmp"
        tmp.write_bytes((out + f"req_id={rid}\n#END\n").encode("utf-8"))
        os.replace(tmp, self.dir / "out" / f"{stem}.res")
        self.flog(f"response written {stem}.res op={req.get('op')}")
        try:
            (self.dir / "in" / base).unlink()
        except OSError:
            pass

    def process_probe(self):
        pin = self.dir / "probe_in.txt"
        if not pin.exists():
            return
        raw, err = self._open_read(pin, shared=True)
        if raw is None:
            return
        nonce = dict(l.split("=", 1) for l in raw.decode("utf-8", "replace").splitlines() if "=" in l).get("nonce", "")
        listing = ",".join(sorted(f.name for f in (self.dir / "in").glob("*"))[:8]) or "(empty)"
        tmp = self.dir / "probe_out.tmp"
        tmp.write_bytes((f"status=OK\nnonce={nonce}\nea_version={self.ea_version}\ndata_path={self.data_path}\nfind_handle=-1\n"
                         f"find_err={self.find_err}\nfound_count={self.found_count}\nopen_fail_total={self.open_fail_total}\n"
                         f"last_open_err={self.last_open_err}\nlast_open_name={self.last_open_name}\nin_listing={listing}\n#END\n").encode())
        os.replace(tmp, self.dir / "probe_out.txt")
        self.flog(f"probe answered nonce={nonce}")
        pin.unlink()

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
                f"ea_version={self.ea_version}\ndata_path={self.data_path}\nchart_symbol={self.chart_symbol}\nnonce={r.get('nonce', '')}\n")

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
    def __init__(self, accept_password=None, journal_text=None, attach_symbols=None, ea_version="1.2.0", ea_data_path=None,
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
