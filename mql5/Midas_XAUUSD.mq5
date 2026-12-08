//+------------------------------------------------------------------+
//|                                                 Midas_XAUUSD.mq5 |
//|                    Project AURUM — MIDAS Executor + Risk Shield  |
//|         Hybrid Deterministic Gold EA + AURELIUS AI Regime Bridge |
//+------------------------------------------------------------------+
#property copyright "Project AURUM"
#property version   "1.00"
#property strict

#include <Trade\Trade.mqh>

enum ENUM_MIDAS_STRATEGY
{
   STRAT_TREND_PULLBACK  = 0, // A+ EMA Stack Trend Pullback
   STRAT_LIQUIDITY_SWEEP = 1  // SMC Liquidity Sweep + Reclaim
};

//--- AI Advisor Settings (AURELIUS Bridge)
input group "=== AURELIUS AI Regime Advisor ==="
input bool     InpEnableAIAdvisor     = true;                           // Enable AURELIUS AI Advisor (false = Base A/B test)
input string   InpAureliusUrl         = "http://127.0.0.1:8787/advise"; // AURELIUS Endpoint (whitelist in MT5 Options)
input string   InpSharedSecret        = "";                             // Optional X-Aurum-Secret Header
input int      InpAdvisorIntervalMin  = 15;                             // AI Refresh Interval (minutes)
input int      InpHttpTimeoutMs       = 20000;                          // WebRequest Timeout (ms)

//--- Strategy Settings
input group "=== MIDAS Entry Engine ==="
input ENUM_MIDAS_STRATEGY InpStrategy = STRAT_TREND_PULLBACK;           // Active A+ Strategy
input double   InpRewardRiskRatio     = 1.8;                            // Target Reward:Risk Ratio
input double   InpMinADX              = 22.0;                           // Min ADX for Trend Pullback
input int      InpSweepLookback       = 20;                             // Lookback Bars for Liquidity Sweep
input int      InpSessionStartHour    = 7;                              // Active Session Start Hour (Broker/UTC)
input int      InpSessionEndHour      = 19;                             // Active Session End Hour (Broker/UTC)

//--- Deterministic Risk Shield (AI CANNOT OVERRIDE)
input group "=== Hard Risk Shield (Non-Negotiable) ==="
input double   InpRiskPerTradePct     = 1.0;                            // Max Risk Per Trade (% Equity)
input double   InpDailyMaxDrawdownPct = 2.5;                            // Daily Loss Kill-Switch (% Equity)
input double   InpMaxSpreadPips       = 3.5;                            // Max Allowed Spread (pips)
input double   InpStepHalfRiskR       = 0.5;                            // Cut SL to -0.5R at X*R Profit
input double   InpAutoBreakevenR      = 0.8;                            // Move SL to Breakeven at X*R Profit
input double   InpBreakevenLockPips   = 1.0;                            // Extra Profit Locked on Breakeven (pips)
input int      InpCooldownAfterLossM  = 20;                             // Cooldown After Loss (minutes)
input ulong    InpMagicNumber         = 770796;                         // EA Magic Number
input bool     InpShowPanel           = true;                           // Show On-Chart AURUM HUD

//--- Global State
CTrade   g_trade;
int      g_hEma20, g_hEma50, g_hEma200, g_hAtr14, g_hRsi14, g_hAdx14;
int      g_hH1Ema20, g_hH1Ema50, g_hH4Ema50, g_hH4Ema200;

datetime g_lastBarTime      = 0;
datetime g_lastAdvisorCall  = 0;
datetime g_cooldownUntil    = 0;
int      g_currentDayOfYear = -1;
double   g_dayStartEquity   = 0.0;
bool     g_dailyHalted      = false;

//--- Cached AURELIUS Verdict
string   g_aiRegime         = "INIT";
string   g_aiAllowedDir     = "PAUSE";
double   g_aiRiskMult       = 0.0;
bool     g_aiBlockNew       = true;
bool     g_aiNewsBlocked    = false;
string   g_aiReason         = "Awaiting initial AURELIUS check...";
long     g_aiDecisionId     = 0;

//+------------------------------------------------------------------+
//| Helper: XAUUSD pip size (0.10 for 2-digit Gold quotes)           |
//+------------------------------------------------------------------+
double PipSize()
{
   int digits = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   if(digits == 2 || digits == 3)
      return 0.10;
   return _Point * 10.0;
}

double CurrentSpreadPips()
{
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   return (ask - bid) / PipSize();
}

//+------------------------------------------------------------------+
//| Expert initialization                                            |
//+------------------------------------------------------------------+
int OnInit()
{
   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(30);

   g_hEma20    = iMA(_Symbol, _Period, 20,  0, MODE_EMA, PRICE_CLOSE);
   g_hEma50    = iMA(_Symbol, _Period, 50,  0, MODE_EMA, PRICE_CLOSE);
   g_hEma200   = iMA(_Symbol, _Period, 200, 0, MODE_EMA, PRICE_CLOSE);
   g_hAtr14    = iATR(_Symbol, _Period, 14);
   g_hRsi14    = iRSI(_Symbol, _Period, 14, PRICE_CLOSE);
   g_hAdx14    = iADX(_Symbol, _Period, 14);

   g_hH1Ema20  = iMA(_Symbol, PERIOD_H1, 20,  0, MODE_EMA, PRICE_CLOSE);
   g_hH1Ema50  = iMA(_Symbol, PERIOD_H1, 50,  0, MODE_EMA, PRICE_CLOSE);
   g_hH4Ema50  = iMA(_Symbol, PERIOD_H4, 50,  0, MODE_EMA, PRICE_CLOSE);
   g_hH4Ema200 = iMA(_Symbol, PERIOD_H4, 200, 0, MODE_EMA, PRICE_CLOSE);

   if(g_hEma20 == INVALID_HANDLE || g_hEma50 == INVALID_HANDLE || g_hEma200 == INVALID_HANDLE ||
      g_hAtr14 == INVALID_HANDLE || g_hRsi14 == INVALID_HANDLE || g_hAdx14 == INVALID_HANDLE)
   {
      Print("[MIDAS] Failed to initialize indicator handles.");
      return INIT_FAILED;
   }

   g_dayStartEquity = AccountInfoDouble(ACCOUNT_EQUITY);
   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   g_currentDayOfYear = dt.day_of_year;

   if(!InpEnableAIAdvisor)
   {
      g_aiRegime     = "BYPASSED_AB_TEST";
      g_aiAllowedDir = "BOTH";
      g_aiRiskMult   = 1.0;
      g_aiBlockNew   = false;
      g_aiReason     = "AI Advisor disabled (Base Deterministic Mode)";
   }

   Print("[MIDAS] Project AURUM initialized on ", _Symbol, " ", EnumToString(_Period));
   UpdateChartHUD();
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   IndicatorRelease(g_hEma20);
   IndicatorRelease(g_hEma50);
   IndicatorRelease(g_hEma200);
   IndicatorRelease(g_hAtr14);
   IndicatorRelease(g_hRsi14);
   IndicatorRelease(g_hAdx14);
   IndicatorRelease(g_hH1Ema20);
   IndicatorRelease(g_hH1Ema50);
   IndicatorRelease(g_hH4Ema50);
   IndicatorRelease(g_hH4Ema200);
   Comment("");
}

//+------------------------------------------------------------------+
//| Track closed losses for automatic post-loss cooldown             |
//+------------------------------------------------------------------+
void OnTradeTransaction(const MqlTradeTransaction &trans,
                        const MqlTradeRequest &request,
                        const MqlTradeResult &result)
{
   if(trans.type != TRADE_TRANSACTION_DEAL_ADD)
      return;
   if(!HistoryDealSelect(trans.deal))
      return;
   if((ulong)HistoryDealGetInteger(trans.deal, DEAL_MAGIC) != InpMagicNumber)
      return;
   if(HistoryDealGetInteger(trans.deal, DEAL_ENTRY) != DEAL_ENTRY_OUT)
      return;

   double profit = HistoryDealGetDouble(trans.deal, DEAL_PROFIT)
                 + HistoryDealGetDouble(trans.deal, DEAL_COMMISSION)
                 + HistoryDealGetDouble(trans.deal, DEAL_SWAP);

   if(profit < 0.0)
   {
      g_cooldownUntil = TimeCurrent() + InpCooldownAfterLossM * 60;
      Print("[MIDAS SHIELD] Loss closed (", DoubleToString(profit, 2),
            "). Cooldown active for ", InpCooldownAfterLossM, " min.");
   }
}

//+------------------------------------------------------------------+
//| Main Tick Loop                                                   |
//+------------------------------------------------------------------+
void OnTick()
{
   UpdateDailyShield();
   ManageOpenPositionBreakeven();

   // Refresh AURELIUS regime advisor on configured cadence
   if(InpEnableAIAdvisor && (TimeCurrent() - g_lastAdvisorCall) >= InpAdvisorIntervalMin * 60)
   {
      RefreshAureliusVerdict();
   }

   if(InpShowPanel)
      UpdateChartHUD();

   // Only evaluate new entries on a newly closed bar (zero tick repainting)
   datetime barTime = iTime(_Symbol, _Period, 0);
   if(barTime == g_lastBarTime)
      return;
   g_lastBarTime = barTime;

   // Shield Gate 1: Daily Max Drawdown Kill-Switch
   if(g_dailyHalted)
      return;

   // Shield Gate 2: Max 1 active position at a time (uncapped daily trade count!)
   if(CountMidasPositions() > 0)
      return;

   // Shield Gate 3: Post-loss cooldown
   if(TimeCurrent() < g_cooldownUntil)
      return;

   // Shield Gate 4: Active Gold liquidity session
   MqlDateTime nowDt;
   TimeToStruct(TimeCurrent(), nowDt);
   if(nowDt.hour < InpSessionStartHour || nowDt.hour > InpSessionEndHour)
      return;

   // Shield Gate 5: Max Spread filter
   if(CurrentSpreadPips() > InpMaxSpreadPips)
      return;

   // AI Gate: Ensure AURELIUS allows trading
   if(InpEnableAIAdvisor && (g_aiBlockNew || g_aiAllowedDir == "PAUSE" || g_aiRiskMult <= 0.0))
      return;

   EvaluateEntryOnClosedBar();
}

//+------------------------------------------------------------------+
//| Daily Drawdown Shield                                            |
//+------------------------------------------------------------------+
void UpdateDailyShield()
{
   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   if(dt.day_of_year != g_currentDayOfYear)
   {
      g_currentDayOfYear = dt.day_of_year;
      g_dayStartEquity   = AccountInfoDouble(ACCOUNT_EQUITY);
      g_dailyHalted      = false;
   }

   double equity = AccountInfoDouble(ACCOUNT_EQUITY);
   if(g_dayStartEquity > 0.0)
   {
      double ddPct = (g_dayStartEquity - equity) / g_dayStartEquity * 100.0;
      if(ddPct >= InpDailyMaxDrawdownPct && !g_dailyHalted)
      {
         g_dailyHalted = true;
         Print("[MIDAS SHIELD] Daily max drawdown hit (", DoubleToString(ddPct, 2),
               "%). New entries halted until tomorrow.");
      }
   }
}

int CountMidasPositions()
{
   int count = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) == _Symbol &&
         (ulong)PositionGetInteger(POSITION_MAGIC) == InpMagicNumber)
         count++;
   }
   return count;
}

//+------------------------------------------------------------------+
//| Auto-Breakeven Protection ("Free Trade" Lock)                    |
//+------------------------------------------------------------------+
void ManageOpenPositionBreakeven()
{
   double lockDist = InpBreakevenLockPips * PipSize();
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber) continue;

      long   type  = PositionGetInteger(POSITION_TYPE);
      double openP = PositionGetDouble(POSITION_PRICE_OPEN);
      double sl    = PositionGetDouble(POSITION_SL);
      double tp    = PositionGetDouble(POSITION_TP);
      if(sl <= 0.0 || tp <= 0.0) continue;

      double initialRisk = (type == POSITION_TYPE_BUY)
                           ? ((tp - openP) / InpRewardRiskRatio)
                           : ((openP - tp) / InpRewardRiskRatio);
      if(initialRisk <= 0.0) continue;

      if(type == POSITION_TYPE_BUY)
      {
         double bid    = SymbolInfoDouble(_Symbol, SYMBOL_BID);
         double beSL   = NormalizeDouble(openP + lockDist, _Digits);
         double halfSL = NormalizeDouble(openP - initialRisk * 0.5, _Digits);
         if(sl < openP && bid >= openP + initialRisk * InpAutoBreakevenR)
         {
            g_trade.PositionModify(ticket, beSL, tp);
            Print("[MIDAS SHIELD] BUY #", ticket, " locked at Breakeven (", beSL, ")");
         }
         else if(sl < halfSL - _Point && bid >= openP + initialRisk * InpStepHalfRiskR)
         {
            g_trade.PositionModify(ticket, halfSL, tp);
            Print("[MIDAS SHIELD] BUY #", ticket, " stepped SL to -0.5R (", halfSL, ")");
         }
      }
      else if(type == POSITION_TYPE_SELL)
      {
         double ask    = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
         double beSL   = NormalizeDouble(openP - lockDist, _Digits);
         double halfSL = NormalizeDouble(openP + initialRisk * 0.5, _Digits);
         if(sl > openP && ask <= openP - initialRisk * InpAutoBreakevenR)
         {
            g_trade.PositionModify(ticket, beSL, tp);
            Print("[MIDAS SHIELD] SELL #", ticket, " locked at Breakeven (", beSL, ")");
         }
         else if(sl > halfSL + _Point && ask <= openP - initialRisk * InpStepHalfRiskR)
         {
            g_trade.PositionModify(ticket, halfSL, tp);
            Print("[MIDAS SHIELD] SELL #", ticket, " stepped SL to -0.5R (", halfSL, ")");
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Indicator Buffer Reader                                          |
//+------------------------------------------------------------------+
double ReadBuf(int handle, int bufferIdx, int shift)
{
   double arr[1];
   if(CopyBuffer(handle, bufferIdx, shift, 1, arr) != 1)
      return 0.0;
   return arr[0];
}

//+------------------------------------------------------------------+
//| A+ Entry Evaluation (Index 1 = Last Closed Bar)                  |
//+------------------------------------------------------------------+
void EvaluateEntryOnClosedBar()
{
   double ema20     = ReadBuf(g_hEma20,  0, 1);
   double ema20Prev = ReadBuf(g_hEma20,  0, 4);
   double ema50     = ReadBuf(g_hEma50,  0, 1);
   double ema200    = ReadBuf(g_hEma200, 0, 1);
   double atr14     = ReadBuf(g_hAtr14,  0, 1);
   double rsi14     = ReadBuf(g_hRsi14,  0, 1);
   double adx14     = ReadBuf(g_hAdx14,  0, 1);

   if(atr14 < 1.2 || ema200 <= 0.0)
      return;

   double o1 = iOpen(_Symbol, _Period, 1);
   double h1 = iHigh(_Symbol, _Period, 1);
   double l1 = iLow(_Symbol, _Period, 1);
   double c1 = iClose(_Symbol, _Period, 1);
   double barRange = h1 - l1;
   if(barRange <= 0.0) return;

   double bodyRatio = MathAbs(c1 - o1) / barRange;
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);

   bool buyAllowed  = (!InpEnableAIAdvisor || g_aiAllowedDir == "LONG_ONLY"  || g_aiAllowedDir == "BOTH");
   bool sellAllowed = (!InpEnableAIAdvisor || g_aiAllowedDir == "SHORT_ONLY" || g_aiAllowedDir == "BOTH");

   if(InpStrategy == STRAT_TREND_PULLBACK)
   {
      if(adx14 < InpMinADX) return;

      // Bullish A+ Pullback
      if(buyAllowed && ema20 > ema50 && ema50 > ema200 && ema20 > ema20Prev && c1 > o1 &&
         l1 <= ema20 + atr14 * 0.25 && l1 >= ema50 - atr14 * 0.40 &&
         c1 > ema20 && bodyRatio >= 0.45 && rsi14 >= 46.0 && rsi14 <= 68.0)
      {
         double swingLow = iLow(_Symbol, _Period, iLowest(_Symbol, _Period, MODE_LOW, 5, 1));
         double sl = MathMin(swingLow - atr14 * 0.25, ask - atr14 * 1.35);
         double risk = ask - sl;
         if(risk >= 1.2 && risk <= atr14 * 3.0)
            ExecuteOrder(ORDER_TYPE_BUY, ask, sl, ask + risk * InpRewardRiskRatio, "MIDAS_TP_BUY");
      }

      // Bearish A+ Pullback
      if(sellAllowed && ema20 < ema50 && ema50 < ema200 && ema20 < ema20Prev && c1 < o1 &&
         h1 >= ema20 - atr14 * 0.25 && h1 <= ema50 + atr14 * 0.40 &&
         c1 < ema20 && bodyRatio >= 0.45 && rsi14 >= 32.0 && rsi14 <= 54.0)
      {
         double swingHigh = iHigh(_Symbol, _Period, iHighest(_Symbol, _Period, MODE_HIGH, 5, 1));
         double sl = MathMax(swingHigh + atr14 * 0.25, bid + atr14 * 1.35);
         double risk = sl - bid;
         if(risk >= 1.2 && risk <= atr14 * 3.0)
            ExecuteOrder(ORDER_TYPE_SELL, bid, sl, bid - risk * InpRewardRiskRatio, "MIDAS_TP_SELL");
      }
   }
   else if(InpStrategy == STRAT_LIQUIDITY_SWEEP)
   {
      double priorLow  = iLow(_Symbol, _Period, iLowest(_Symbol, _Period, MODE_LOW, InpSweepLookback, 2));
      double priorHigh = iHigh(_Symbol, _Period, iHighest(_Symbol, _Period, MODE_HIGH, InpSweepLookback, 2));
      double lowerWick = MathMin(o1, c1) - l1;
      double upperWick = h1 - MathMax(o1, c1);

      if(buyAllowed && ema50 > ema200 && l1 < priorLow - atr14 * 0.10 && c1 > priorLow &&
         c1 > o1 && lowerWick >= barRange * 0.35)
      {
         double sl = l1 - atr14 * 0.35;
         double risk = ask - sl;
         if(risk >= 1.2 && risk <= atr14 * 3.0)
            ExecuteOrder(ORDER_TYPE_BUY, ask, sl, ask + risk * InpRewardRiskRatio, "MIDAS_SWEEP_BUY");
      }

      if(sellAllowed && ema50 < ema200 && h1 > priorHigh + atr14 * 0.10 && c1 < priorHigh &&
         c1 < o1 && upperWick >= barRange * 0.35)
      {
         double sl = h1 + atr14 * 0.35;
         double risk = sl - bid;
         if(risk >= 1.2 && risk <= atr14 * 3.0)
            ExecuteOrder(ORDER_TYPE_SELL, bid, sl, bid - risk * InpRewardRiskRatio, "MIDAS_SWEEP_SELL");
      }
   }
}

//+------------------------------------------------------------------+
//| Deterministic Position Sizing + Hard SL/TP Order Execution       |
//+------------------------------------------------------------------+
void ExecuteOrder(ENUM_ORDER_TYPE orderType, double entry, double sl, double tp, string comment)
{
   double aiScale = InpEnableAIAdvisor ? MathMin(1.0, MathMax(0.0, g_aiRiskMult)) : 1.0;
   double effectiveRiskPct = InpRiskPerTradePct * aiScale;
   if(effectiveRiskPct <= 0.0) return;

   double equity     = AccountInfoDouble(ACCOUNT_EQUITY);
   double riskMoney  = equity * (effectiveRiskPct / 100.0);
   double slDist     = MathAbs(entry - sl);
   double tickSize   = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   double tickValue  = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   if(tickSize <= 0.0 || tickValue <= 0.0 || slDist <= 0.0) return;

   double lossPerLot = (slDist / tickSize) * tickValue;
   if(lossPerLot <= 0.0) return;

   double minLot  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double maxLot  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   double lotStep = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);

   double rawLots = riskMoney / lossPerLot;
   double lots = MathFloor(rawLots / lotStep) * lotStep;
   lots = MathMax(minLot, MathMin(maxLot, lots));

   sl = NormalizeDouble(sl, _Digits);
   tp = NormalizeDouble(tp, _Digits);

   bool ok = (orderType == ORDER_TYPE_BUY)
             ? g_trade.Buy(lots, _Symbol, 0.0, sl, tp, comment)
             : g_trade.Sell(lots, _Symbol, 0.0, sl, tp, comment);

   if(ok)
      Print("[MIDAS] Opened ", comment, " lots=", lots, " SL=", sl, " TP=", tp,
            " (AI#", g_aiDecisionId, " ", g_aiRegime, ")");
   else
      Print("[MIDAS] Order failed: ", g_trade.ResultRetcode(), " ", g_trade.ResultRetcodeDescription());
}

//+------------------------------------------------------------------+
//| Call AURELIUS Local/Cloud HTTP JSON Server via MT5 WebRequest    |
//+------------------------------------------------------------------+
void RefreshAureliusVerdict()
{
   g_lastAdvisorCall = TimeCurrent();

   double h1e20  = ReadBuf(g_hH1Ema20,  0, 1);
   double h1e50  = ReadBuf(g_hH1Ema50,  0, 1);
   double h4e50  = ReadBuf(g_hH4Ema50,  0, 1);
   double h4e200 = ReadBuf(g_hH4Ema200, 0, 1);
   double atr14  = ReadBuf(g_hAtr14,    0, 1);
   double adx14  = ReadBuf(g_hAdx14,    0, 1);
   double rsi14  = ReadBuf(g_hRsi14,    0, 1);

   string h1Trend = (h1e20 > h1e50) ? "BULL" : ((h1e20 < h1e50) ? "BEAR" : "NEUTRAL");
   string h4Trend = (h4e50 > h4e200) ? "BULL" : ((h4e50 < h4e200) ? "BEAR" : "NEUTRAL");
   double bid     = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double eq      = AccountInfoDouble(ACCOUNT_EQUITY);
   double dayPnl  = (g_dayStartEquity > 0.0) ? ((eq - g_dayStartEquity) / g_dayStartEquity * 100.0) : 0.0;

   string jsonBody = StringFormat(
      "{\"symbol\":\"%s\",\"timeframe\":\"%s\",\"price\":%.2f,\"spread_pips\":%.2f,"
      "\"h4_trend\":\"%s\",\"h1_trend\":\"%s\",\"atr_m15\":%.2f,\"adx_m15\":%.2f,"
      "\"rsi_m15\":%.2f,\"open_positions\":%d,\"daily_pnl_pct\":%.2f}",
      _Symbol, EnumToString(_Period), bid, CurrentSpreadPips(),
      h4Trend, h1Trend, atr14, adx14, rsi14, CountMidasPositions(), dayPnl
   );

   char postData[];
   int len = StringToCharArray(jsonBody, postData, 0, WHOLE_ARRAY, CP_UTF8);
   if(len > 0) ArrayResize(postData, len - 1); // strip null terminator

   string headers = "Content-Type: application/json\r\n";
   if(StringLen(InpSharedSecret) > 0)
      headers += "X-Aurum-Secret: " + InpSharedSecret + "\r\n";

   char   resultData[];
   string resultHeaders;
   ResetLastError();
   int httpCode = WebRequest("POST", InpAureliusUrl, headers, InpHttpTimeoutMs, postData, resultData, resultHeaders);

   if(httpCode != 200)
   {
      g_aiRegime     = "OFFLINE_PAUSE";
      g_aiAllowedDir = "PAUSE";
      g_aiRiskMult   = 0.0;
      g_aiBlockNew   = true;
      g_aiReason     = StringFormat("WebRequest failed (HTTP=%d, Err=%d). Check URL whitelist.", httpCode, GetLastError());
      Print("[MIDAS -> AURELIUS] ", g_aiReason);
      return;
   }

   string resp = CharArrayToString(resultData, 0, WHOLE_ARRAY, CP_UTF8);
   g_aiRegime      = JsonExtractString(resp, "regime", "CHOP_AVOID");
   g_aiAllowedDir  = JsonExtractString(resp, "allowed_direction", "PAUSE");
   g_aiReason      = JsonExtractString(resp, "reason", "Parsed");
   g_aiRiskMult    = JsonExtractDouble(resp, "risk_multiplier", 0.0);
   g_aiBlockNew    = JsonExtractBool(resp, "block_new_trades", true);
   g_aiNewsBlocked = JsonExtractBool(resp, "news_blocked", false);
   g_aiDecisionId  = (long)JsonExtractDouble(resp, "decision_id", 0.0);

   Print("[AURELIUS #", g_aiDecisionId, "] ", g_aiRegime, " | ", g_aiAllowedDir,
         " | Risk x", DoubleToString(g_aiRiskMult, 2), " | ", g_aiReason);
}

//+------------------------------------------------------------------+
//| Minimal Dependency-Free JSON Field Parsers                       |
//+------------------------------------------------------------------+
string JsonExtractString(const string json, const string key, const string fallback)
{
   string needle = "\"" + key + "\"";
   int pos = StringFind(json, needle);
   if(pos < 0) return fallback;
   int colon = StringFind(json, ":", pos + StringLen(needle));
   if(colon < 0) return fallback;
   int q1 = StringFind(json, "\"", colon + 1);
   if(q1 < 0) return fallback;
   int q2 = StringFind(json, "\"", q1 + 1);
   if(q2 < 0) return fallback;
   return StringSubstr(json, q1 + 1, q2 - q1 - 1);
}

double JsonExtractDouble(const string json, const string key, const double fallback)
{
   string needle = "\"" + key + "\"";
   int pos = StringFind(json, needle);
   if(pos < 0) return fallback;
   int colon = StringFind(json, ":", pos + StringLen(needle));
   if(colon < 0) return fallback;
   int start = colon + 1;
   while(start < StringLen(json) && (StringGetCharacter(json, start) == ' '))
      start++;
   int end = start;
   while(end < StringLen(json))
   {
      ushort ch = StringGetCharacter(json, end);
      if((ch >= '0' && ch <= '9') || ch == '.' || ch == '-')
         end++;
      else
         break;
   }
   if(end <= start) return fallback;
   return StringToDouble(StringSubstr(json, start, end - start));
}

bool JsonExtractBool(const string json, const string key, const bool fallback)
{
   string needle = "\"" + key + "\"";
   int pos = StringFind(json, needle);
   if(pos < 0) return fallback;
   int colon = StringFind(json, ":", pos + StringLen(needle));
   if(colon < 0) return fallback;
   string tail = StringSubstr(json, colon + 1, 10);
   if(StringFind(tail, "true") >= 0) return true;
   if(StringFind(tail, "false") >= 0) return false;
   return fallback;
}

//+------------------------------------------------------------------+
//| On-Chart Status HUD (Upgraded Video 7 Panel)                     |
//+------------------------------------------------------------------+
void UpdateChartHUD()
{
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   double ddPct = (g_dayStartEquity > 0.0) ? ((g_dayStartEquity - eq) / g_dayStartEquity * 100.0) : 0.0;
   string shieldStatus = g_dailyHalted ? "HALTED (DAILY DD HIT)" :
                         (TimeCurrent() < g_cooldownUntil ? "COOLDOWN" : "ARMED");

   string hud = StringFormat(
      "=== PROJECT AURUM :: MIDAS + AURELIUS ===\n"
      "Strategy   : %s | Spread: %.1f / %.1f pips\n"
      "Shield     : %s | Daily DD: %.2f%% / %.1f%%\n"
      "AURELIUS   : %s | Allowed: %s | Risk x%.2f\n"
      "News Guard : %s\n"
      "AI Reason  : %s",
      EnumToString(InpStrategy), CurrentSpreadPips(), InpMaxSpreadPips,
      shieldStatus, ddPct, InpDailyMaxDrawdownPct,
      g_aiRegime, g_aiAllowedDir, g_aiRiskMult,
      g_aiNewsBlocked ? "BLOCKED (USD RED-FOLDER)" : "CLEAR",
      g_aiReason
   );
   Comment(hud);
}
//+------------------------------------------------------------------+
