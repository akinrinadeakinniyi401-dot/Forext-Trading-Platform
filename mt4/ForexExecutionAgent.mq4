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


#define EA_VERSION "1.2.0"      // must equal EXPECTED_EA_VERSION in windows_agent/agent/__init__.py
#define STATUS_FILE "bridge\\status.txt"
#define MQLDIR "MQL4"
ulong g_last_status = 0;
#define SLOT_FILE "slot_0.cmd"
#define LOG_FILE "bridge\\ea_log.txt"
#define PROBE_IN "bridge\\probe_in.txt"
#define PROBE_OUT "bridge\\probe_out.txt"
int    g_log_lines = 0;
int    g_routine_logged = 0;
long   g_find_handle = 0;
int    g_find_err = 0;
int    g_found_count = 0;
int    g_open_fail_total = 0;
int    g_last_open_err = 0;
string g_last_open_name = "";
string g_last_logkey = "";
uint   g_last_logkey_time = 0;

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
              "portable=" + (StringCompare(TerminalInfoString(TERMINAL_PATH), DataPath(), false) == 0 ? "1" : "0") + "\n" +
              "find_err=" + IntegerToString(g_find_err) + "\n" +
              "found_count=" + IntegerToString(g_found_count) + "\n" +
              "open_fail_total=" + IntegerToString(g_open_fail_total) + "\n" +
              "log_lines=" + IntegerToString(g_log_lines) + "\n" +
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

//--- bridge file layer (EA 1.2.0) ------------------------------------------------------------
// * Binary reads/writes with EXPLICIT sharing flags: no exclusive handles for antivirus/indexers/the agent to collide with, and no
//   dependence on text-mode, BOM or CRLF behaviour.
// * The response name comes from the REQUEST FILE NAME (<id>.cmd -> <id>.res), never from parsed contents.
// * Responses are written to <name>.tmp and renamed with FileMove: the agent can never read a half-written response.
// * Every step is logged to bridge\ea_log.txt (the agent reads it) and to the Experts log.
void FLog(const string msg)
{
   Print("FEA ", msg);
   if(g_log_lines > 4000) return;
   g_log_lines++;
   int h = FileOpen(LOG_FILE, FILE_READ | FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_SHARE_READ | FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) return;
   FileSeek(h, 0, SEEK_END);
   FileWriteString(h, TimeToString(TimeLocal(), TIME_DATE | TIME_SECONDS) + " " + msg + "\r\n");
   FileClose(h);
}

// the same message at most once every 10 s (a failing poll repeats 5 times a second)
void FLogLimited(const string key, const string msg)
{
   uint now = GetTickCount();
   if(key == g_last_logkey && now - g_last_logkey_time < 10000) return;
   g_last_logkey = key;
   g_last_logkey_time = now;
   FLog(msg);
}

bool ReadAll(const string path, string &text, int &err)
{
   text = "";
   err = 0;
   ResetLastError();
   int h = FileOpen(path, FILE_READ | FILE_BIN | FILE_SHARE_READ | FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) { err = GetLastError(); return false; }
   int size = (int)FileSize(h);
   if(size > 0)
   {
      uchar buf[];
      ArrayResize(buf, size);
      FileReadArray(h, buf, 0, size);
      text = CharArrayToString(buf, 0, size, CP_UTF8);
   }
   FileClose(h);
   if(StringLen(text) > 0 && StringGetCharacter(text, 0) == 0xFEFF) text = StringSubstr(text, 1);
   return true;
}

void ParseRequest(const string text)
{
   ArrayResize(g_keys, 0);
   ArrayResize(g_vals, 0);
   string lines[];
   int n = StringSplit(text, '\n', lines);
   for(int i = 0; i < n; i++)
   {
      string line = RTrim(lines[i]);
      int p = StringFind(line, "=");
      if(p > 0)
      {
         int k = ArraySize(g_keys);
         ArrayResize(g_keys, k + 1);
         ArrayResize(g_vals, k + 1);
         g_keys[k] = StringSubstr(line, 0, p);
         g_vals[k] = StringSubstr(line, p + 1);
      }
   }
}

bool WriteAtomic(const string path, const string text, int &err)
{
   err = 0;
   string tmp = path + ".tmp";
   uchar buf[];
   int n = StringToCharArray(text, buf, 0, WHOLE_ARRAY, CP_UTF8);
   if(n > 0) n--;                       // drop the terminating zero
   ResetLastError();
   int h = FileOpen(tmp, FILE_WRITE | FILE_BIN | FILE_SHARE_READ | FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE) { err = GetLastError(); return false; }
   if(n > 0) FileWriteArray(h, buf, 0, n);
   FileClose(h);
   ResetLastError();
   if(!FileMove(tmp, 0, path, FILE_REWRITE)) { err = GetLastError(); return false; }
   return true;
}

string ReadText(const string path)
{
   string t;
   int e;
   if(!ReadAll(path, t, e)) return "";
   return t;
}

string BaseName(const string name)
{
   for(int i = StringLen(name) - 1; i >= 0; i--)
   {
      ushort c = StringGetCharacter(name, i);
      if(c == '\\' || c == '/') return StringSubstr(name, i + 1);
   }
   return name;
}

bool InList(const string &names[], const string item)
{
   for(int i = 0; i < ArraySize(names); i++)
      if(names[i] == item) return true;
   return false;
}

string ListIn()
{
   string name, out = "";
   ResetLastError();
   long fh = FileFindFirst(IN_DIR + "*", name);
   if(fh == INVALID_HANDLE) return "(empty)";
   int c = 0;
   do
   {
      if(c < 8) out += (c > 0 ? "," : "") + BaseName(name);
      c++;
   }
   while(FileFindNext(fh, name));
   FileFindClose(fh);
   if(c > 8) out += ",+" + IntegerToString(c - 8) + " more";
   return out;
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
   Out("nonce", P("nonce"));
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
bool IsRoutine(const string op)
{
   return (op == "PING" || op == "POSITIONS" || op == "ACCOUNT" || op == "TICKS" || op == "RATES" || op == "HISTORY" || op == "SPEC" || op == "SYMBOLS");
}

void HandleRequest(const string base)
{
   string path = IN_DIR + base;
   string stem = StringSubstr(base, 0, StringLen(base) - 4);
   string text;
   int err;
   if(!ReadAll(path, text, err))
   {
      g_open_fail_total++;
      g_last_open_err = err;
      g_last_open_name = base;
      FLogLimited("openfail", "cannot open request " + base + " err=" + IntegerToString(err) + " (retrying on the next poll)");
      return;
   }
   ParseRequest(text);
   string id = P("id");
   string op = P("op");
   string cmd_id = P("cmd_id");
   if(StringLen(id) == 0) id = stem;
   bool routine = IsRoutine(op);
   bool verbose = (!routine || g_routine_logged < 60);
   if(verbose)
   {
      if(routine) g_routine_logged++;
      FLog("request file=" + base + " bytes=" + IntegerToString(StringLen(text)) + " keys=" + IntegerToString(ArraySize(g_keys)) + " op=" + op + " id=" + id);
   }
   bool idem = (op == "OPEN" || op == "MODIFY" || op == "CLOSE") && StringLen(cmd_id) > 0;
   string done_path = DONE_DIR + cmd_id + ".res";
   string resp_path = OUT_DIR + stem + ".res";
   int werr = 0;
   if(idem && FileIsExist(done_path))
   {
      // replay the stored result, do NOT trade again
      if(WriteAtomic(resp_path, ReadText(done_path) + "replayed=1\nreq_id=" + id + "\n#END\n", werr))
      {
         FLog("replayed stored result for cmd " + cmd_id);
         FileDelete(path);
      }
      else FLogLimited("wrfail", "cannot write response " + resp_path + " err=" + IntegerToString(werr));
      return;
   }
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
   if(idem) WriteAtomic(done_path, g_out, werr);
   if(!WriteAtomic(resp_path, g_out + "req_id=" + id + "\n#END\n", werr))
   {
      FLogLimited("wrfail", "cannot write response " + resp_path + " err=" + IntegerToString(werr) + " (request kept, retrying)");
      return;
   }
   if(verbose) FLog("response written " + stem + ".res op=" + op + " bytes=" + IntegerToString(StringLen(g_out)));
   if(!FileDelete(path)) FLogLimited("delfail", "could not delete request " + base + " err=" + IntegerToString(GetLastError()));
}

int FindRequests(string &names[])
{
   ArrayResize(names, 0);
   string name;
   ResetLastError();
   long fh = FileFindFirst(IN_DIR + "*.cmd", name);
   g_find_handle = fh;
   if(fh == INVALID_HANDLE) g_find_err = GetLastError();      // 4099 = nothing found (normal when idle)
   else
   {
      g_find_err = 0;
      do
      {
         string base = BaseName(name);                        // tolerate a returned path prefix
         int L = StringLen(base);
         if(L > 4 && StringSubstr(base, L - 4) == ".cmd")
         {
            int n = ArraySize(names);
            ArrayResize(names, n + 1);
            names[n] = base;
         }
      }
      while(FileFindNext(fh, name) && ArraySize(names) < 20);
      FileFindClose(fh);
   }
   // the fixed-name slot is checked directly: it works even if directory enumeration is broken on this machine
   if(FileIsExist(IN_DIR + SLOT_FILE) && !InList(names, SLOT_FILE))
   {
      int n2 = ArraySize(names);
      ArrayResize(names, n2 + 1);
      names[n2] = SLOT_FILE;
   }
   g_found_count = ArraySize(names);
   return g_found_count;
}

void ProcessRequests()
{
   string names[];
   if(FindRequests(names) == 0) return;
   for(int i = 0; i < ArraySize(names); i++) HandleRequest(names[i]);
}

// Probe mailbox: fixed file names, no directory enumeration. Lets the agent tell "EA alive but cannot discover/open requests"
// from "EA not servicing the bridge at all", and reports what the EA itself sees.
void ProcessProbe()
{
   if(!FileIsExist(PROBE_IN)) return;
   string text;
   int err;
   if(!ReadAll(PROBE_IN, text, err))
   {
      FLogLimited("probefail", "cannot open probe_in.txt err=" + IntegerToString(err));
      return;
   }
   ParseRequest(text);
   string nonce = P("nonce");
   string r = "status=OK\nnonce=" + nonce + "\nea_version=" + EA_VERSION + "\ndata_path=" + DataPath() +
              "\nfind_handle=" + IntegerToString(g_find_handle) + "\nfind_err=" + IntegerToString(g_find_err) +
              "\nfound_count=" + IntegerToString(g_found_count) + "\nopen_fail_total=" + IntegerToString(g_open_fail_total) +
              "\nlast_open_err=" + IntegerToString(g_last_open_err) + "\nlast_open_name=" + g_last_open_name +
              "\nin_listing=" + ListIn() + "\n";
   int werr;
   if(WriteAtomic(PROBE_OUT, r + "#END\n", werr))
   {
      FLog("probe answered nonce=" + nonce + " find_err=" + IntegerToString(g_find_err) + " in_listing=" + ListIn());
      FileDelete(PROBE_IN);
   }
   else FLogLimited("probewr", "cannot write probe_out.txt err=" + IntegerToString(werr));
}

int OnInit()
{
   EnsureFolders();
   int lh = FileOpen(LOG_FILE, FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_SHARE_READ | FILE_SHARE_WRITE);   // start a fresh bridge log
   if(lh != INVALID_HANDLE) FileClose(lh);
   if(!EventSetMillisecondTimer(PollMilliseconds))
   {
      Print("FEA init FAILED: EventSetMillisecondTimer error ", GetLastError());
      return INIT_FAILED;
   }
   WriteStatus("init");
   FLog("init version=" + EA_VERSION + " terminal_path=" + TerminalInfoString(TERMINAL_PATH) + " data_path=" + DataPath() +
        " portable=" + (StringCompare(TerminalInfoString(TERMINAL_PATH), DataPath(), false) == 0 ? "1" : "0") +
        " in_dir_exists=" + (FileIsExist("bridge\\in\\") ? "1" : "0") + " poll_ms=" + IntegerToString(PollMilliseconds));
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
   ProcessProbe();
   ulong now = GetTickCount();
   if(now - g_last_status >= 1000) { g_last_status = now; WriteStatus("running"); }
}
void OnTick() {}
