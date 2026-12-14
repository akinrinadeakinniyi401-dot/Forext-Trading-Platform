//+------------------------------------------------------------------+
//| ForexExecutionAgent.mq4                                          |
//| File-bridge execution agent for the Telegram trading platform.   |
//| Same protocol as the MT5 agent. No network code, no credentials. |
//| Docs: https://docs.mql4.com/trading/ordersend                    |
//+------------------------------------------------------------------+
#property copyright "Trading Platform"
#property version   "1.00"
#property strict

input int PollMilliseconds = 200;

#define IN_DIR   "bridge\\in\\"
#define OUT_DIR  "bridge\\out\\"
#define DONE_DIR "bridge\\done\\"


#define EA_VERSION "1.1.0"      // must equal EXPECTED_EA_VERSION in windows_agent/agent/__init__.py
#define STATUS_FILE "bridge\\status.txt"
#define MQLDIR "MQL4"
ulong g_last_status = 0;

string DataPath() { return TerminalInfoString(TERMINAL_DATA_PATH); }

void EnsureFolders()
{
   FolderCreate("bridge");
   FolderCreate("bridge\\in");
   FolderCreate("bridge\\out");
   FolderCreate("bridge\\done");
}

// Rewritten about once a second. The agent reads it to prove the EA is alive AND writing to the folder the agent watches.
void WriteStatus(const string state)
{
   int h = FileOpen(STATUS_FILE, FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_SHARE_READ | FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) return;
   string s = "ea_version=" + EA_VERSION + "\n" +
              "state=" + state + "\n" +
              "data_path=" + DataPath() + "\n" +
              "files_path=" + DataPath() + "\\" + MQLDIR + "\\Files\n" +
              "symbol=" + _Symbol + "\n" +
              "period=" + IntegerToString((int)_Period) + "\n" +
              "login=" + IntegerToString((long)AccountInfoInteger(ACCOUNT_LOGIN)) + "\n" +
              "connected=" + (TerminalInfoInteger(TERMINAL_CONNECTED) ? "1" : "0") + "\n" +
              "trade_allowed=" + (TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) ? "1" : "0") + "\n" +
              "time=" + IntegerToString((long)TimeLocal()) + "\n";
   FileWriteString(h, s);
   FileClose(h);
}

string g_keys[];
string g_vals[];
string g_out = "";

string P(const string key, const string def = "")
{
   for(int i = 0; i < ArraySize(g_keys); i++)
      if(g_keys[i] == key) return g_vals[i];
   return def;
}
void Begin()            { g_out = "status=OK\n"; }
void Out(const string k, const string v) { g_out += k + "=" + v + "\n"; }
void Row(const string r) { g_out += "R|" + r + "\n"; }
void Fail(const string msg, const int rc = 0)
{
   g_out = "status=ERR\nerror=" + msg + "\nretcode=" + IntegerToString(rc) + "\n";
}
string D(const double v, const int digits = 8) { return DoubleToString(v, digits); }
string RTrim(string s)
{
   int n = StringLen(s);
   while(n > 0)
   {
      ushort c = StringGetCharacter(s, n - 1);
      if(c == 13 || c == 10 || c == 32 || c == 9) n--; else break;
   }
   return StringSubstr(s, 0, n);
}

bool ReadRequest(const string path)
{
   ArrayResize(g_keys, 0);
   ArrayResize(g_vals, 0);
   int h = FileOpen(path, FILE_READ | FILE_TXT | FILE_ANSI);
   if(h == INVALID_HANDLE) return false;
   while(!FileIsEnding(h))
   {
      string line = RTrim(FileReadString(h));
      int p = StringFind(line, "=");
      if(p > 0)
      {
         int n = ArraySize(g_keys);
         ArrayResize(g_keys, n + 1);
         ArrayResize(g_vals, n + 1);
         g_keys[n] = StringSubstr(line, 0, p);
         g_vals[n] = StringSubstr(line, p + 1);
      }
   }
   FileClose(h);
   return true;
}

void WriteText(const string path, const string text)
{
   int h = FileOpen(path, FILE_WRITE | FILE_TXT | FILE_ANSI);
   if(h == INVALID_HANDLE) return;
   FileWriteString(h, text);
   FileClose(h);
}

string ReadText(const string path)
{
   int h = FileOpen(path, FILE_READ | FILE_TXT | FILE_ANSI);
   if(h == INVALID_HANDLE) return "";
   string all = "";
   while(!FileIsEnding(h)) all += FileReadString(h) + "\n";
   FileClose(h);
   return all;
}

int Tf(const string s)
{
   if(s == "M1")  return PERIOD_M1;
   if(s == "M5")  return PERIOD_M5;
   if(s == "M15") return PERIOD_M15;
   if(s == "M30") return PERIOD_M30;
   if(s == "H1")  return PERIOD_H1;
   if(s == "H4")  return PERIOD_H4;
   if(s == "D1")  return PERIOD_D1;
   return PERIOD_M5;
}

double NormVolume(const string sym, double vol)
{
   double step = MarketInfo(sym, MODE_LOTSTEP);
   double vmin = MarketInfo(sym, MODE_MINLOT);
   double vmax = MarketInfo(sym, MODE_MAXLOT);
   if(step <= 0) step = 0.01;
   vol = MathFloor(vol / step + 1e-9) * step;
   if(vol < vmin) vol = 0.0;           // never round UP
   if(vol > vmax) vol = vmax;
   return NormalizeDouble(vol, 8);
}

string DirName(const int type) { return type == OP_BUY ? "BUY" : "SELL"; }

//--- operations --------------------------------------------------------
void OpPing()
{
   Begin();
   Out("login", IntegerToString(AccountNumber()));
   Out("connected", IsConnected() ? "1" : "0");
   Out("trade_allowed", IsTradeAllowed() ? "1" : "0");
   Out("server", AccountServer());
   Out("build", IntegerToString(TerminalInfoInteger(TERMINAL_BUILD)));
   Out("ea_version", EA_VERSION);
   Out("data_path", DataPath());
   Out("chart_symbol", _Symbol);
}

void OpAccount()
{
   Begin();
   Out("login", IntegerToString(AccountNumber()));
   Out("server", AccountServer());
   Out("balance", D(AccountBalance(), 2));
   Out("equity", D(AccountEquity(), 2));
   Out("margin", D(AccountMargin(), 2));
   Out("free_margin", D(AccountFreeMargin(), 2));
   Out("currency", AccountCurrency());
   Out("leverage", IntegerToString(AccountLeverage()));
   Out("is_demo", IsDemo() ? "1" : "0");
   Out("margin_mode", "HEDGING");
   Out("trade_allowed", (IsTradeAllowed() && IsExpertEnabled()) ? "1" : "0");
}

void OpPositions()
{
   Begin();
   for(int i = 0; i < OrdersTotal(); i++)
   {
      if(!OrderSelect(i, SELECT_BY_POS, MODE_TRADES)) continue;
      if(OrderType() > OP_SELL) continue;      // pending orders are not positions
      string comment = OrderComment();
      StringReplace(comment, "|", "/");
      Row(IntegerToString(OrderTicket()) + "|" + OrderSymbol() + "|" + DirName(OrderType()) + "|" + D(OrderLots()) + "|" +
          D(OrderOpenPrice(), 8) + "|" + D(OrderStopLoss(), 8) + "|" + D(OrderTakeProfit(), 8) + "|" +
          IntegerToString((long)OrderOpenTime()) + "|" + D(OrderProfit(), 2) + "|" + D(OrderSwap(), 2) + "|" +
          D(OrderCommission(), 2) + "|" + IntegerToString(OrderMagicNumber()) + "|" + comment);
   }
}

void OpHistory()
{
   Begin();
   datetime from = (datetime)StringToInteger(P("from", "0"));
   for(int i = OrdersHistoryTotal() - 1; i >= 0; i--)
   {
      if(!OrderSelect(i, SELECT_BY_POS, MODE_HISTORY)) continue;
      if(OrderType() > OP_SELL) continue;
      if(OrderCloseTime() < from) continue;
      string comment = OrderComment();
      StringReplace(comment, "|", "/");
      Row(IntegerToString(OrderTicket()) + "|" + OrderSymbol() + "|" + DirName(OrderType()) + "|" + D(OrderLots()) + "|" +
          D(OrderOpenPrice(), 8) + "|" + D(OrderClosePrice(), 8) + "|" + IntegerToString((long)OrderOpenTime()) + "|" +
          IntegerToString((long)OrderCloseTime()) + "|" + D(OrderProfit(), 2) + "|" + D(OrderSwap(), 2) + "|" +
          D(OrderCommission(), 2) + "|" + IntegerToString(OrderMagicNumber()) + "|" + comment);
   }
}

string SymbolRow(const string s)
{
   bool allowed = (MarketInfo(s, MODE_TRADEALLOWED) > 0) && (SymbolInfoInteger(s, SYMBOL_TRADE_MODE) == SYMBOL_TRADE_MODE_FULL);
   return s + "|" + IntegerToString((int)MarketInfo(s, MODE_DIGITS)) + "|" + D(MarketInfo(s, MODE_POINT)) + "|" +
          D(MarketInfo(s, MODE_TICKSIZE)) + "|" + D(MarketInfo(s, MODE_TICKVALUE)) + "|" + D(MarketInfo(s, MODE_LOTSIZE), 2) + "|" +
          D(MarketInfo(s, MODE_MINLOT)) + "|" + D(MarketInfo(s, MODE_MAXLOT)) + "|" + D(MarketInfo(s, MODE_LOTSTEP)) + "|" +
          IntegerToString((int)MarketInfo(s, MODE_STOPLEVEL)) + "|" + D(MarketInfo(s, MODE_MARGINREQUIRED), 2) + "|" + (allowed ? "1" : "0");
}

void OpSymbols()
{
   Begin();
   int total = SymbolsTotal(false);
   for(int i = 0; i < total && i < 3000; i++)
   {
      string s = SymbolName(i, false);
      if(StringFind(s, "|") >= 0) continue;
      Row(SymbolRow(s));
   }
}

void OpSpec()
{
   Begin();
   string list[];
   int n = StringSplit(P("symbols"), ',', list);
   for(int i = 0; i < n; i++)
   {
      if(!SymbolSelect(list[i], true)) continue;
      RefreshRates();
      Row(SymbolRow(list[i]));
   }
}

void OpRates()
{
   Begin();
   string sym = P("symbol");
   if(!SymbolSelect(sym, true)) { Fail("unknown symbol"); return; }
   int count = (int)StringToInteger(P("count", "300"));
   if(count > 1000) count = 1000;
   MqlRates r[];
   ArraySetAsSeries(r, false);
   int got = CopyRates(sym, Tf(P("tf", "M5")), 0, count, r);
   if(got <= 0) { Fail("no rates"); return; }
   for(int i = 0; i < got; i++)
      Row(IntegerToString((long)r[i].time) + "|" + D(r[i].open, 8) + "|" + D(r[i].high, 8) + "|" + D(r[i].low, 8) + "|" + D(r[i].close, 8) + "|" +
          IntegerToString((long)r[i].tick_volume) + "|" + IntegerToString(r[i].spread));
}

void OpTicks()
{
   Begin();
   string list[];
   int n = StringSplit(P("symbols"), ',', list);
   for(int i = 0; i < n; i++)
   {
      SymbolSelect(list[i], true);
      double bid = MarketInfo(list[i], MODE_BID), ask = MarketInfo(list[i], MODE_ASK);
      if(bid > 0 && ask > 0) Row(list[i] + "|" + D(bid, 8) + "|" + D(ask, 8));
   }
}

bool FindOpenByComment(const string comment, int &ticket)
{
   for(int i = 0; i < OrdersTotal(); i++)
   {
      if(!OrderSelect(i, SELECT_BY_POS, MODE_TRADES)) continue;
      if(OrderType() <= OP_SELL && OrderComment() == comment) { ticket = OrderTicket(); return true; }
   }
   return false;
}

void FillFromOrder(const int ticket)
{
   if(OrderSelect(ticket, SELECT_BY_TICKET))
   {
      Out("ticket", IntegerToString(ticket));
      Out("price", D(OrderOpenPrice(), 8));
      Out("volume", D(OrderLots()));
      Out("sl", D(OrderStopLoss(), 8));
      Out("tp", D(OrderTakeProfit(), 8));
   }
}

void OpOpen()
{
   string sym = P("symbol"), dir = P("dir"), comment = P("comment");
   int magic = (int)StringToInteger(P("magic", "0"));
   if(!SymbolSelect(sym, true)) { Fail("unknown symbol"); return; }
   double vol = NormVolume(sym, StringToDouble(P("volume", "0")));
   if(vol <= 0) { Fail("volume below broker minimum"); return; }
   int digits = (int)MarketInfo(sym, MODE_DIGITS);
   double sl = NormalizeDouble(StringToDouble(P("sl", "0")), digits);
   double tp = NormalizeDouble(StringToDouble(P("tp", "0")), digits);
   if(sl <= 0) { Fail("refusing to open a position without Stop Loss"); return; }
   int existing;
   if(StringLen(comment) > 0 && FindOpenByComment(comment, existing))
   { Begin(); Out("replayed", "1"); FillFromOrder(existing); Out("deal", "0"); return; }
   int slip = (int)StringToInteger(P("deviation", "10"));
   int type = (dir == "BUY") ? OP_BUY : OP_SELL;
   int ticket = -1, err = 0;
   for(int attempt = 0; attempt < 3 && ticket < 0; attempt++)
   {
      RefreshRates();
      double price = (type == OP_BUY) ? MarketInfo(sym, MODE_ASK) : MarketInfo(sym, MODE_BID);
      ticket = OrderSend(sym, type, vol, price, slip, sl, tp, comment, magic, 0, clrNONE);
      if(ticket < 0)
      {
         err = GetLastError();
         if(err != 135 && err != 136 && err != 138 && err != 146) break;   // retry only on price changed / off quotes / requote / busy
         Sleep(300);
      }
   }
   if(ticket < 0) { Fail("OrderSend failed", err); return; }
   Begin();
   Out("deal", IntegerToString(ticket));
   FillFromOrder(ticket);
}

void OpModify()
{
   int ticket = (int)StringToInteger(P("ticket"));
   if(!OrderSelect(ticket, SELECT_BY_TICKET) || OrderCloseTime() != 0) { Fail("position not found"); return; }
   int digits = (int)MarketInfo(OrderSymbol(), MODE_DIGITS);
   double sl = OrderStopLoss(), tp = OrderTakeProfit();
   if(StringLen(P("sl")) > 0) sl = NormalizeDouble(StringToDouble(P("sl")), digits);
   if(StringLen(P("tp")) > 0) tp = NormalizeDouble(StringToDouble(P("tp")), digits);
   if(sl <= 0) { Fail("refusing to remove Stop Loss"); return; }
   if(!OrderModify(ticket, OrderOpenPrice(), sl, tp, 0, clrNONE)) { Fail("OrderModify failed", GetLastError()); return; }
   Begin();
   FillFromOrder(ticket);
}

void OpClose()
{
   int ticket = (int)StringToInteger(P("ticket"));
   if(!OrderSelect(ticket, SELECT_BY_TICKET) || OrderCloseTime() != 0) { Fail("position not found"); return; }
   string sym = OrderSymbol();
   double lots = OrderLots();
   double want = StringToDouble(P("volume", "0"));
   if(want > 0 && want < lots - 1e-9) lots = NormVolume(sym, want);
   int slip = (int)StringToInteger(P("deviation", "30"));
   int type = OrderType();
   bool ok = false;
   int err = 0;
   double price = 0;
   for(int attempt = 0; attempt < 3 && !ok; attempt++)
   {
      RefreshRates();
      price = (type == OP_BUY) ? MarketInfo(sym, MODE_BID) : MarketInfo(sym, MODE_ASK);
      ok = OrderClose(ticket, lots, price, slip, clrNONE);
      if(!ok) { err = GetLastError(); if(err != 135 && err != 136 && err != 138 && err != 146) break; Sleep(300); }
   }
   if(!ok) { Fail("OrderClose failed", err); return; }
   Begin();
   Out("ticket", IntegerToString(ticket));
   Out("deal", IntegerToString(ticket));
   Out("price", D(price, 8));
   Out("volume", D(lots));
}

void OpLookup()
{
   string comment = P("comment");
   Begin();
   int t;
   if(StringLen(comment) > 0 && FindOpenByComment(comment, t))
   { Out("found", "1"); FillFromOrder(t); Out("deal", IntegerToString(t)); return; }
   if(StringLen(comment) > 0)
   {
      datetime since = TimeCurrent() - 2 * 86400;
      for(int i = OrdersHistoryTotal() - 1; i >= 0; i--)
      {
         if(!OrderSelect(i, SELECT_BY_POS, MODE_HISTORY)) continue;
         if(OrderOpenTime() < since) continue;
         if(OrderType() <= OP_SELL && StringFind(OrderComment(), comment) == 0)
         {
            Out("found", "1");
            Out("ticket", IntegerToString(OrderTicket()));
            Out("deal", IntegerToString(OrderTicket()));
            Out("price", D(OrderOpenPrice(), 8));
            Out("volume", D(OrderLots()));
            return;
         }
      }
   }
   Out("found", "0");
}

//--- request handling ----------------------------------------------------
void HandleRequest(const string fname)
{
   if(!ReadRequest(IN_DIR + fname)) return;
   string id = P("id"), op = P("op"), cmd_id = P("cmd_id");
   bool idem = (op == "OPEN" || op == "MODIFY" || op == "CLOSE") && StringLen(cmd_id) > 0;
   string done_path = DONE_DIR + cmd_id + ".res";
   if(idem && FileIsExist(done_path))
   {
      WriteText(OUT_DIR + id + ".res", ReadText(done_path) + "replayed=1\n#END\n");
      FileDelete(IN_DIR + fname);
      return;
   }
   if(op != "PING" && op != "POSITIONS" && op != "ACCOUNT" && op != "TICKS" && op != "RATES") Print("FEA request op=", op, " id=", id);
   Begin();
   if(op == "PING") OpPing();
   else if(op == "ACCOUNT") OpAccount();
   else if(op == "POSITIONS") OpPositions();
   else if(op == "HISTORY") OpHistory();
   else if(op == "SYMBOLS") OpSymbols();
   else if(op == "SPEC") OpSpec();
   else if(op == "RATES") OpRates();
   else if(op == "TICKS") OpTicks();
   else if(op == "OPEN") OpOpen();
   else if(op == "MODIFY") OpModify();
   else if(op == "CLOSE") OpClose();
   else if(op == "LOOKUP") OpLookup();
   else Fail("unknown op");
   if(idem) WriteText(done_path, g_out);
   WriteText(OUT_DIR + id + ".res", g_out + "#END\n");
   FileDelete(IN_DIR + fname);
}

void ProcessRequests()
{
   string names[];
   string name;
   long fh = FileFindFirst(IN_DIR + "*.cmd", name);
   if(fh == INVALID_HANDLE) return;
   do
   {
      int n = ArraySize(names);
      ArrayResize(names, n + 1);
      names[n] = name;
   }
   while(FileFindNext(fh, name) && ArraySize(names) < 20);
   FileFindClose(fh);
   for(int i = 0; i < ArraySize(names); i++) HandleRequest(names[i]);
}

int OnInit()
{
   EnsureFolders();
   if(!EventSetMillisecondTimer(PollMilliseconds))
   {
      Print("FEA init FAILED: EventSetMillisecondTimer error ", GetLastError());
      return INIT_FAILED;
   }
   WriteStatus("init");
   Print("FEA init ok version=", EA_VERSION, " data_path=", DataPath(), " files=", DataPath(), "\\MQL4\\Files symbol=", _Symbol,
         " period=", (int)_Period, " login=", AccountNumber(), " trade_allowed=", IsTradeAllowed());
   return INIT_SUCCEEDED;
}
void OnDeinit(const int reason)
{
   Print("FEA deinit reason=", reason);
   WriteStatus("stopped");
   EventKillTimer();
}
void OnTimer()
{
   ProcessRequests();
   ulong now = GetTickCount();
   if(now - g_last_status >= 1000) { g_last_status = now; WriteStatus("running"); }
}
void OnTick() {}
