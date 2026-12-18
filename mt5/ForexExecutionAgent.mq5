//+------------------------------------------------------------------+
//| ForexExecutionAgent.mq5                                          |
//| File-bridge execution agent for the Telegram trading platform.   |
//| - Polls MQL5/Files/bridge/in/*.cmd, answers in bridge/out/*.res  |
//| - Contains NO network code and NO credentials.                   |
//| - Idempotent: every OPEN/MODIFY/CLOSE stores its result under    |
//|   bridge/done/<cmd_id>.res and replays it on redelivery.         |
//| Docs: CTrade https://www.mql5.com/en/docs/standardlibrary/tradeclasses/ctrade |
//+------------------------------------------------------------------+
#property copyright "Trading Platform"
#property version   "1.00"
#property strict

#include <Trade\Trade.mqh>

input int PollMilliseconds = 200;   // request polling interval

#define IN_DIR   "bridge\\in\\"
#define OUT_DIR  "bridge\\out\\"
#define DONE_DIR "bridge\\done\\"


#define EA_VERSION "1.2.0"      // must equal EXPECTED_EA_VERSION in windows_agent/agent/__init__.py
#define STATUS_FILE "bridge\\status.txt"
#define MQLDIR "MQL5"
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

CTrade g_trade;
string g_keys[];
string g_vals[];
string g_out = "";

//--- helpers -----------------------------------------------------------
string P(const string key, const string def = "")
{
   for(int i = 0; i < ArraySize(g_keys); i++)
      if(g_keys[i] == key) return g_vals[i];
   return def;
}
void Begin()            { g_out = "status=OK\n"; }
void Out(const string k, const string v) { g_out += k + "=" + v + "\n"; }
void Row(const string r) { g_out += "R|" + r + "\n"; }
void Fail(const string msg, const long rc = 0)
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

ENUM_TIMEFRAMES Tf(const string s)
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

string MarginModeName()
{
   ENUM_ACCOUNT_MARGIN_MODE m = (ENUM_ACCOUNT_MARGIN_MODE)AccountInfoInteger(ACCOUNT_MARGIN_MODE);
   if(m == ACCOUNT_MARGIN_MODE_RETAIL_HEDGING) return "HEDGING";
   return "NETTING";
}

double NormVolume(const string sym, double vol)
{
   double step = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   double vmin = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double vmax = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   if(step <= 0) step = 0.01;
   vol = MathFloor(vol / step + 1e-9) * step;
   if(vol < vmin) vol = 0.0;           // never round UP: risk limits were computed for the requested size
   if(vol > vmax) vol = vmax;
   return NormalizeDouble(vol, 8);
}

//--- operations --------------------------------------------------------
void OpPing()
{
   Begin();
   Out("login", IntegerToString((long)AccountInfoInteger(ACCOUNT_LOGIN)));
   Out("connected", TerminalInfoInteger(TERMINAL_CONNECTED) ? "1" : "0");
   Out("trade_allowed", (TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) && MQLInfoInteger(MQL_TRADE_ALLOWED)) ? "1" : "0");
   Out("server", AccountInfoString(ACCOUNT_SERVER));
   Out("build", IntegerToString((long)TerminalInfoInteger(TERMINAL_BUILD)));
   Out("ea_version", EA_VERSION);
   Out("nonce", P("nonce"));                 // handshake: the agent verifies version and data folder before trusting this EA
   Out("data_path", DataPath());
   Out("chart_symbol", _Symbol);
}

void OpAccount()
{
   Begin();
   Out("login", IntegerToString((long)AccountInfoInteger(ACCOUNT_LOGIN)));
   Out("server", AccountInfoString(ACCOUNT_SERVER));
   Out("balance", D(AccountInfoDouble(ACCOUNT_BALANCE), 2));
   Out("equity", D(AccountInfoDouble(ACCOUNT_EQUITY), 2));
   Out("margin", D(AccountInfoDouble(ACCOUNT_MARGIN), 2));
   Out("free_margin", D(AccountInfoDouble(ACCOUNT_MARGIN_FREE), 2));
   Out("currency", AccountInfoString(ACCOUNT_CURRENCY));
   Out("leverage", IntegerToString((long)AccountInfoInteger(ACCOUNT_LEVERAGE)));
   Out("is_demo", AccountInfoInteger(ACCOUNT_TRADE_MODE) == ACCOUNT_TRADE_MODE_DEMO ? "1" : "0");
   Out("margin_mode", MarginModeName());
   Out("trade_allowed", (AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) && AccountInfoInteger(ACCOUNT_TRADE_EXPERT)) ? "1" : "0");
}

string DirName(const long type) { return type == POSITION_TYPE_BUY ? "BUY" : "SELL"; }

void OpPositions()
{
   Begin();
   int total = PositionsTotal();
   for(int i = 0; i < total; i++)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0 || !PositionSelectByTicket(t)) continue;
      string comment = PositionGetString(POSITION_COMMENT);
      StringReplace(comment, "|", "/");
      Row(IntegerToString((long)t) + "|" + PositionGetString(POSITION_SYMBOL) + "|" + DirName(PositionGetInteger(POSITION_TYPE)) + "|" +
          D(PositionGetDouble(POSITION_VOLUME)) + "|" + D(PositionGetDouble(POSITION_PRICE_OPEN), 8) + "|" +
          D(PositionGetDouble(POSITION_SL), 8) + "|" + D(PositionGetDouble(POSITION_TP), 8) + "|" +
          IntegerToString((long)PositionGetInteger(POSITION_TIME)) + "|" + D(PositionGetDouble(POSITION_PROFIT), 2) + "|" +
          D(PositionGetDouble(POSITION_SWAP), 2) + "|0|" + IntegerToString((long)PositionGetInteger(POSITION_MAGIC)) + "|" + comment);
   }
}

void OpHistory()
{
   Begin();
   datetime from = (datetime)StringToInteger(P("from", "0"));
   if(!HistorySelect(from, TimeCurrent() + 86400)) return;
   ulong ids[];
   int total = HistoryDealsTotal();
   for(int i = 0; i < total; i++)
   {
      ulong d = HistoryDealGetTicket(i);
      long entry = HistoryDealGetInteger(d, DEAL_ENTRY);
      if(entry != DEAL_ENTRY_OUT && entry != DEAL_ENTRY_OUT_BY && entry != DEAL_ENTRY_INOUT) continue;
      long type = HistoryDealGetInteger(d, DEAL_TYPE);
      if(type != DEAL_TYPE_BUY && type != DEAL_TYPE_SELL) continue;
      ulong pid = (ulong)HistoryDealGetInteger(d, DEAL_POSITION_ID);
      bool known = false;
      for(int k = 0; k < ArraySize(ids); k++) if(ids[k] == pid) { known = true; break; }
      if(!known) { int n = ArraySize(ids); ArrayResize(ids, n + 1); ids[n] = pid; }
   }
   for(int k = 0; k < ArraySize(ids); k++)
   {
      if(PositionSelectByTicket(ids[k])) continue;     // still open: not a closed position yet
      if(!HistorySelectByPosition(ids[k])) continue;
      double vol_in = 0, px_in = 0, px_out = 0, profit = 0, swap = 0, comm = 0;
      datetime t_in = 0, t_out = 0;
      string sym = "", comment = "";
      long dir = -1, magic = 0;
      int n = HistoryDealsTotal();
      for(int i = 0; i < n; i++)
      {
         ulong d = HistoryDealGetTicket(i);
         long entry = HistoryDealGetInteger(d, DEAL_ENTRY);
         long type = HistoryDealGetInteger(d, DEAL_TYPE);
         profit += HistoryDealGetDouble(d, DEAL_PROFIT);
         swap += HistoryDealGetDouble(d, DEAL_SWAP);
         comm += HistoryDealGetDouble(d, DEAL_COMMISSION);
         if(entry == DEAL_ENTRY_IN)
         {
            if(t_in == 0) { t_in = (datetime)HistoryDealGetInteger(d, DEAL_TIME); px_in = HistoryDealGetDouble(d, DEAL_PRICE);
                            comment = HistoryDealGetString(d, DEAL_COMMENT); magic = HistoryDealGetInteger(d, DEAL_MAGIC);
                            dir = (type == DEAL_TYPE_BUY) ? POSITION_TYPE_BUY : POSITION_TYPE_SELL; }
            vol_in += HistoryDealGetDouble(d, DEAL_VOLUME);
            sym = HistoryDealGetString(d, DEAL_SYMBOL);
         }
         else if(entry == DEAL_ENTRY_OUT || entry == DEAL_ENTRY_OUT_BY || entry == DEAL_ENTRY_INOUT)
         {
            t_out = (datetime)HistoryDealGetInteger(d, DEAL_TIME);
            px_out = HistoryDealGetDouble(d, DEAL_PRICE);
         }
      }
      if(dir < 0 || t_out == 0) continue;
      StringReplace(comment, "|", "/");
      Row(IntegerToString((long)ids[k]) + "|" + sym + "|" + DirName(dir) + "|" + D(vol_in) + "|" + D(px_in) + "|" + D(px_out) + "|" +
          IntegerToString((long)t_in) + "|" + IntegerToString((long)t_out) + "|" + D(profit, 2) + "|" + D(swap, 2) + "|" + D(comm, 2) +
          "|" + IntegerToString(magic) + "|" + comment);
   }
}

string SymbolRow(const string s)
{
   double tv = SymbolInfoDouble(s, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tv <= 0) tv = SymbolInfoDouble(s, SYMBOL_TRADE_TICK_VALUE);
   double margin = 0;
   double ask = SymbolInfoDouble(s, SYMBOL_ASK);
   if(ask > 0) OrderCalcMargin(ORDER_TYPE_BUY, s, 1.0, ask, margin);
   bool allowed = (SymbolInfoInteger(s, SYMBOL_TRADE_MODE) == SYMBOL_TRADE_MODE_FULL);
   return s + "|" + IntegerToString((long)SymbolInfoInteger(s, SYMBOL_DIGITS)) + "|" + D(SymbolInfoDouble(s, SYMBOL_POINT)) + "|" +
          D(SymbolInfoDouble(s, SYMBOL_TRADE_TICK_SIZE)) + "|" + D(tv) + "|" + D(SymbolInfoDouble(s, SYMBOL_TRADE_CONTRACT_SIZE), 2) + "|" +
          D(SymbolInfoDouble(s, SYMBOL_VOLUME_MIN)) + "|" + D(SymbolInfoDouble(s, SYMBOL_VOLUME_MAX)) + "|" + D(SymbolInfoDouble(s, SYMBOL_VOLUME_STEP)) +
          "|" + IntegerToString((long)SymbolInfoInteger(s, SYMBOL_TRADE_STOPS_LEVEL)) + "|" + D(margin, 2) + "|" + (allowed ? "1" : "0");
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

void OpSpec()   // full spec incl. margin for specific symbols (selects them into Market Watch first)
{
   Begin();
   string list[];
   int n = StringSplit(P("symbols"), ',', list);
   for(int i = 0; i < n; i++)
   {
      if(!SymbolSelect(list[i], true)) continue;
      MqlTick tk;
      for(int w = 0; w < 10 && !SymbolInfoTick(list[i], tk); w++) Sleep(100);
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
          IntegerToString((long)r[i].tick_volume) + "|" + IntegerToString((long)r[i].spread));
}

void OpTicks()
{
   Begin();
   string list[];
   int n = StringSplit(P("symbols"), ',', list);
   for(int i = 0; i < n; i++)
   {
      MqlTick tk;
      SymbolSelect(list[i], true);
      if(SymbolInfoTick(list[i], tk)) Row(list[i] + "|" + D(tk.bid, 8) + "|" + D(tk.ask, 8));
   }
}

bool FindPositionByComment(const string comment, ulong &ticket, double &price, double &vol)
{
   for(int i = 0; i < PositionsTotal(); i++)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0 || !PositionSelectByTicket(t)) continue;
      if(PositionGetString(POSITION_COMMENT) == comment)
      { ticket = t; price = PositionGetDouble(POSITION_PRICE_OPEN); vol = PositionGetDouble(POSITION_VOLUME); return true; }
   }
   return false;
}

void FillFromPosition(const ulong ticket)
{
   if(PositionSelectByTicket(ticket))
   {
      Out("ticket", IntegerToString((long)ticket));
      Out("price", D(PositionGetDouble(POSITION_PRICE_OPEN), 8));
      Out("volume", D(PositionGetDouble(POSITION_VOLUME)));
      Out("sl", D(PositionGetDouble(POSITION_SL), 8));
      Out("tp", D(PositionGetDouble(POSITION_TP), 8));
   }
}

bool TradeOk(const uint rc)
{
   return (rc == TRADE_RETCODE_DONE || rc == TRADE_RETCODE_DONE_PARTIAL || rc == TRADE_RETCODE_PLACED);
}

void OpOpen()
{
   string sym = P("symbol"), dir = P("dir"), comment = P("comment");
   ulong magic = (ulong)StringToInteger(P("magic", "0"));
   if(!SymbolSelect(sym, true)) { Fail("unknown symbol"); return; }
   double vol = NormVolume(sym, StringToDouble(P("volume", "0")));
   if(vol <= 0) { Fail("volume below broker minimum"); return; }
   int digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   double sl = NormalizeDouble(StringToDouble(P("sl", "0")), digits);
   double tp = NormalizeDouble(StringToDouble(P("tp", "0")), digits);
   if(sl <= 0) { Fail("refusing to open a position without Stop Loss"); return; }
   // second line of defence against duplicates: a position carrying this comment already exists
   ulong et; double ep, ev;
   if(StringLen(comment) > 0 && FindPositionByComment(comment, et, ep, ev))
   { Begin(); Out("replayed", "1"); FillFromPosition(et); Out("deal", "0"); return; }
   g_trade.SetExpertMagicNumber(magic);
   g_trade.SetDeviationInPoints((ulong)StringToInteger(P("deviation", "10")));
   g_trade.SetTypeFillingBySymbol(sym);
   bool sent = (dir == "BUY") ? g_trade.Buy(vol, sym, 0.0, sl, tp, comment) : g_trade.Sell(vol, sym, 0.0, sl, tp, comment);
   uint rc = g_trade.ResultRetcode();
   if(!sent || !TradeOk(rc)) { Fail(g_trade.ResultRetcodeDescription(), (long)rc); return; }
   ulong deal = g_trade.ResultDeal();
   ulong pos = 0;
   HistorySelect(TimeCurrent() - 300, TimeCurrent() + 60);
   if(deal > 0) pos = (ulong)HistoryDealGetInteger(deal, DEAL_POSITION_ID);
   if(pos == 0) pos = g_trade.ResultOrder();
   Begin();
   Out("deal", IntegerToString((long)deal));
   Out("retcode", IntegerToString((long)rc));
   if(PositionSelectByTicket(pos)) FillFromPosition(pos);
   else { Out("ticket", IntegerToString((long)pos)); Out("price", D(g_trade.ResultPrice(), 8)); Out("volume", D(g_trade.ResultVolume())); }
}

void OpModify()
{
   ulong ticket = (ulong)StringToInteger(P("ticket"));
   if(!PositionSelectByTicket(ticket)) { Fail("position not found"); return; }
   string sym = PositionGetString(POSITION_SYMBOL);
   int digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   double sl = PositionGetDouble(POSITION_SL), tp = PositionGetDouble(POSITION_TP);
   if(StringLen(P("sl")) > 0) sl = NormalizeDouble(StringToDouble(P("sl")), digits);
   if(StringLen(P("tp")) > 0) tp = NormalizeDouble(StringToDouble(P("tp")), digits);
   if(sl <= 0) { Fail("refusing to remove Stop Loss"); return; }
   bool sent = g_trade.PositionModify(ticket, sl, tp);
   uint rc = g_trade.ResultRetcode();
   if(!sent || !TradeOk(rc)) { Fail(g_trade.ResultRetcodeDescription(), (long)rc); return; }
   Begin();
   Out("retcode", IntegerToString((long)rc));
   FillFromPosition(ticket);
}

void OpClose()
{
   ulong ticket = (ulong)StringToInteger(P("ticket"));
   if(!PositionSelectByTicket(ticket)) { Fail("position not found"); return; }
   double vol = StringToDouble(P("volume", "0"));
   ulong dev = (ulong)StringToInteger(P("deviation", "30"));
   string sym = PositionGetString(POSITION_SYMBOL);
   g_trade.SetTypeFillingBySymbol(sym);
   bool sent;
   if(vol > 0 && vol < PositionGetDouble(POSITION_VOLUME) - 1e-9)
      sent = g_trade.PositionClosePartial(ticket, NormVolume(sym, vol), dev);
   else
      sent = g_trade.PositionClose(ticket, dev);
   uint rc = g_trade.ResultRetcode();
   if(!sent || !TradeOk(rc)) { Fail(g_trade.ResultRetcodeDescription(), (long)rc); return; }
   Begin();
   Out("ticket", IntegerToString((long)ticket));
   Out("deal", IntegerToString((long)g_trade.ResultDeal()));
   Out("price", D(g_trade.ResultPrice(), 8));
   Out("volume", D(g_trade.ResultVolume()));
   Out("retcode", IntegerToString((long)rc));
}

void OpLookup()
{
   string comment = P("comment");
   Begin();
   ulong t; double px, v;
   if(StringLen(comment) > 0 && FindPositionByComment(comment, t, px, v))
   { Out("found", "1"); FillFromPosition(t); Out("deal", "0"); return; }
   if(StringLen(comment) > 0 && HistorySelect(TimeCurrent() - 2 * 86400, TimeCurrent() + 60))
   {
      for(int i = HistoryDealsTotal() - 1; i >= 0; i--)
      {
         ulong d = HistoryDealGetTicket(i);
         if(HistoryDealGetInteger(d, DEAL_ENTRY) == DEAL_ENTRY_IN && HistoryDealGetString(d, DEAL_COMMENT) == comment)
         {
            Out("found", "1");
            Out("ticket", IntegerToString((long)HistoryDealGetInteger(d, DEAL_POSITION_ID)));
            Out("deal", IntegerToString((long)d));
            Out("price", D(HistoryDealGetDouble(d, DEAL_PRICE), 8));
            Out("volume", D(HistoryDealGetDouble(d, DEAL_VOLUME)));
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

void CleanOldDone()
{
   string name;
   long fh = FileFindFirst(DONE_DIR + "*.res", name);
   if(fh == INVALID_HANDLE) return;
   do
   {
      datetime m = (datetime)FileGetInteger(DONE_DIR + name, FILE_MODIFY_DATE);
      if(m > 0 && TimeLocal() - m > 3 * 86400) FileDelete(DONE_DIR + name);
   }
   while(FileFindNext(fh, name));
   FileFindClose(fh);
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
   CleanOldDone();
   WriteStatus("init");
   FLog("init version=" + EA_VERSION + " terminal_path=" + TerminalInfoString(TERMINAL_PATH) + " data_path=" + DataPath() +
        " portable=" + (StringCompare(TerminalInfoString(TERMINAL_PATH), DataPath(), false) == 0 ? "1" : "0") +
        " in_dir_exists=" + (FileIsExist("bridge\\in\\") ? "1" : "0") + " poll_ms=" + IntegerToString(PollMilliseconds));
   Print("FEA init ok version=", EA_VERSION, " data_path=", DataPath(), " files=", DataPath(), "\\MQL5\\Files symbol=", _Symbol,
         " period=", (int)_Period, " login=", AccountInfoInteger(ACCOUNT_LOGIN), " terminal_trade_allowed=", TerminalInfoInteger(TERMINAL_TRADE_ALLOWED),
         " mql_trade_allowed=", MQLInfoInteger(MQL_TRADE_ALLOWED));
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
   ulong now = GetTickCount64();
   if(now - g_last_status >= 1000) { g_last_status = now; WriteStatus("running"); }
}
void OnTick() {}
