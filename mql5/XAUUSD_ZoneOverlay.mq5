//+------------------------------------------------------------------+
//|                                           XAUUSD_ZoneOverlay.mq5 |
//|                            XAUUSD SMC+SNR Scanner Visual Overlay |
//|           Read-only chart indicator: never places/modifies trades|
//+------------------------------------------------------------------+
#property copyright "XAUUSD SMC+SNR Scanner Overlay"
#property version   "1.00"
#property indicator_chart_window
#property indicator_plots 0

#define OBJ_PREFIX "XAUZ_"

//--- Input parameters
input string InpFileName          = "xauusd_zones_overlay.tsv"; // File TSV dari Python scanner
input int    InpRefreshSeconds    = 3;                          // Interval refresh (detik)
input bool   InpShowSMC           = true;                       // Tampilkan zona SMC
input bool   InpShowSNR           = true;                       // Tampilkan zona SNR
input bool   InpShowFVG           = true;                       // Tampilkan zona FVG
input bool   InpShowPlanLines     = true;                       // Tampilkan garis Plan Entry/SL/TP
input bool   InpShowLabels        = true;                       // Tampilkan teks label zona
input bool   InpShowCornerInfo    = true;                       // Tampilkan ringkasan di sudut chart
input double InpMinScore          = 0.0;                        // Filter skor minimum (0 = semua)
input int    InpExtendBarsRight   = 15;                         // Perpanjang kotak ke kanan (bar)
input bool   InpFillZones         = true;                       // Isi warna kotak zona (fill)
input bool   InpStrictSymbolMatch = true;                       // Cocokkan simbol dasar (mis. XAUUSD)

input color  InpColorSmcSupply    = clrCrimson;                 // Warna SMC Supply
input color  InpColorSmcDemand    = clrMediumSeaGreen;          // Warna SMC Demand
input color  InpColorSnrRes       = clrDarkOrange;              // Warna SNR Resistance
input color  InpColorSnrSup       = clrDodgerBlue;              // Warna SNR Support
input color  InpColorFvgBear      = clrPlum;                    // Warna Bearish FVG
input color  InpColorFvgBull      = clrDeepSkyBlue;             // Warna Bullish FVG
input color  InpColorPlanEntry    = clrGold;                    // Warna Garis Plan Entry
input color  InpColorPlanSL       = clrRed;                     // Warna Garis Plan SL
input color  InpColorPlanTP       = clrLimeGreen;               // Warna Garis Plan TP
input int    InpFontSize          = 8;                          // Ukuran font label

//--- Internal state
string   g_last_fingerprint = "";
datetime g_last_bar_time    = 0;

//+------------------------------------------------------------------+
//| Hapus hanya objek milik indikator ini (prefix XAUZ_)             |
//+------------------------------------------------------------------+
void ClearOverlayObjects()
{
   for(int i = ObjectsTotal(0, 0, -1) - 1; i >= 0; i--)
   {
      string name = ObjectName(0, i, 0, -1);
      if(StringFind(name, OBJ_PREFIX) == 0)
         ObjectDelete(0, name);
   }
}

//+------------------------------------------------------------------+
//| Normalisasi base symbol (contoh: XAUUSDc / XAUUSD.pro -> XAUUSD) |
//+------------------------------------------------------------------+
string BaseSymbol6(string sym)
{
   StringToUpper(sym);
   StringTrimLeft(sym);
   StringTrimRight(sym);
   if(StringLen(sym) >= 6)
      return StringSubstr(sym, 0, 6);
   return sym;
}

//+------------------------------------------------------------------+
//| Buka file TSV dari MQL5/Files, fallback ke Common/Files          |
//+------------------------------------------------------------------+
int OpenOverlayFile()
{
   int flags = FILE_READ | FILE_TXT | FILE_ANSI | FILE_SHARE_READ | FILE_SHARE_WRITE;
   int handle = FileOpen(InpFileName, flags);
   if(handle != INVALID_HANDLE)
      return handle;
   handle = FileOpen(InpFileName, flags | FILE_COMMON);
   return handle;
}

//+------------------------------------------------------------------+
//| Buat/perbarui objek persegi panjang zona                         |
//+------------------------------------------------------------------+
void DrawZoneRect(const string obj_name,
                  datetime t1,
                  datetime t2,
                  double p1,
                  double p2,
                  color clr,
                  ENUM_LINE_STYLE style,
                  int width)
{
   if(ObjectCreate(0, obj_name, OBJ_RECTANGLE, 0, t1, p1, t2, p2))
   {
      ObjectSetInteger(0, obj_name, OBJPROP_COLOR, clr);
      ObjectSetInteger(0, obj_name, OBJPROP_STYLE, style);
      ObjectSetInteger(0, obj_name, OBJPROP_WIDTH, width);
      ObjectSetInteger(0, obj_name, OBJPROP_FILL, InpFillZones);
      ObjectSetInteger(0, obj_name, OBJPROP_BACK, true);
      ObjectSetInteger(0, obj_name, OBJPROP_SELECTABLE, false);
      ObjectSetInteger(0, obj_name, OBJPROP_SELECTED, false);
      ObjectSetInteger(0, obj_name, OBJPROP_HIDDEN, true);
   }
}

//+------------------------------------------------------------------+
//| Buat label teks di kanan kotak zona                              |
//+------------------------------------------------------------------+
void DrawZoneText(const string obj_name,
                  datetime t_pos,
                  double p_pos,
                  const string text,
                  color clr)
{
   if(!InpShowLabels || text == "")
      return;
   if(ObjectCreate(0, obj_name, OBJ_TEXT, 0, t_pos, p_pos))
   {
      ObjectSetString(0, obj_name, OBJPROP_TEXT, text);
      ObjectSetString(0, obj_name, OBJPROP_FONT, "Consolas");
      ObjectSetInteger(0, obj_name, OBJPROP_FONTSIZE, MathMax(6, InpFontSize));
      ObjectSetInteger(0, obj_name, OBJPROP_COLOR, clr);
      ObjectSetInteger(0, obj_name, OBJPROP_ANCHOR, ANCHOR_LEFT);
      ObjectSetInteger(0, obj_name, OBJPROP_BACK, false);
      ObjectSetInteger(0, obj_name, OBJPROP_SELECTABLE, false);
      ObjectSetInteger(0, obj_name, OBJPROP_SELECTED, false);
      ObjectSetInteger(0, obj_name, OBJPROP_HIDDEN, true);
   }
}

//+------------------------------------------------------------------+
//| Buat garis horizontal Plan Entry / SL / TP                       |
//+------------------------------------------------------------------+
void DrawPlanLine(const string obj_name,
                  datetime t1,
                  datetime t2,
                  double price,
                  color clr,
                  const string label)
{
   if(price <= 0.0)
      return;
   if(ObjectCreate(0, obj_name, OBJ_TREND, 0, t1, price, t2, price))
   {
      ObjectSetInteger(0, obj_name, OBJPROP_COLOR, clr);
      ObjectSetInteger(0, obj_name, OBJPROP_STYLE, STYLE_DASHDOT);
      ObjectSetInteger(0, obj_name, OBJPROP_WIDTH, 1);
      ObjectSetInteger(0, obj_name, OBJPROP_RAY_RIGHT, false);
      ObjectSetInteger(0, obj_name, OBJPROP_BACK, true);
      ObjectSetInteger(0, obj_name, OBJPROP_SELECTABLE, false);
      ObjectSetInteger(0, obj_name, OBJPROP_SELECTED, false);
      ObjectSetInteger(0, obj_name, OBJPROP_HIDDEN, true);
   }
   DrawZoneText(obj_name + "_T", t2, price, " " + label, clr);
}

//+------------------------------------------------------------------+
//| Buat label info di sudut chart (tanpa mengganggu Comment())      |
//+------------------------------------------------------------------+
void DrawCornerInfo(const string line1, const string line2)
{
   if(!InpShowCornerInfo)
      return;
   string n1 = OBJ_PREFIX + "INFO_1";
   if(ObjectCreate(0, n1, OBJ_LABEL, 0, 0, 0))
   {
      ObjectSetInteger(0, n1, OBJPROP_CORNER, CORNER_LEFT_LOWER);
      ObjectSetInteger(0, n1, OBJPROP_XDISTANCE, 10);
      ObjectSetInteger(0, n1, OBJPROP_YDISTANCE, 28);
      ObjectSetString(0, n1, OBJPROP_TEXT, line1);
      ObjectSetString(0, n1, OBJPROP_FONT, "Consolas");
      ObjectSetInteger(0, n1, OBJPROP_FONTSIZE, MathMax(7, InpFontSize));
      ObjectSetInteger(0, n1, OBJPROP_COLOR, clrSilver);
      ObjectSetInteger(0, n1, OBJPROP_SELECTABLE, false);
      ObjectSetInteger(0, n1, OBJPROP_HIDDEN, true);
   }
   string n2 = OBJ_PREFIX + "INFO_2";
   if(ObjectCreate(0, n2, OBJ_LABEL, 0, 0, 0))
   {
      ObjectSetInteger(0, n2, OBJPROP_CORNER, CORNER_LEFT_LOWER);
      ObjectSetInteger(0, n2, OBJPROP_XDISTANCE, 10);
      ObjectSetInteger(0, n2, OBJPROP_YDISTANCE, 14);
      ObjectSetString(0, n2, OBJPROP_TEXT, line2);
      ObjectSetString(0, n2, OBJPROP_FONT, "Consolas");
      ObjectSetInteger(0, n2, OBJPROP_FONTSIZE, MathMax(7, InpFontSize));
      ObjectSetInteger(0, n2, OBJPROP_COLOR, clrLightGray);
      ObjectSetInteger(0, n2, OBJPROP_SELECTABLE, false);
      ObjectSetInteger(0, n2, OBJPROP_HIDDEN, true);
   }
}

//+------------------------------------------------------------------+
//| Muat ulang file TSV dan gambar seluruh overlay zona               |
//+------------------------------------------------------------------+
void RefreshOverlay(const bool force_redraw = false)
{
   int handle = OpenOverlayFile();
   if(handle == INVALID_HANDLE)
   {
      g_last_fingerprint = "";
      ClearOverlayObjects();
      DrawCornerInfo("XAUUSD Overlay: Menunggu file " + InpFileName, "Jalankan 'scan' / 'scan all' / 'pantau' di xauusd1.py");
      ChartRedraw(0);
      return;
   }

   string lines[];
   int line_count = 0;
   string fingerprint = "";
   while(!FileIsEnding(handle))
   {
      string ln = FileReadString(handle);
      StringTrimRight(ln);
      if(ln == "" || StringFind(ln, "KIND\t") == 0)
         continue;
      ArrayResize(lines, line_count + 1);
      lines[line_count] = ln;
      line_count++;
      if(StringFind(ln, "META\t") != 0)
         fingerprint += ln + "\n";
   }
   FileClose(handle);

   datetime cur_bar = iTime(_Symbol, _Period, 0);
   bool bar_changed = (cur_bar != 0 && cur_bar != g_last_bar_time);
   if(!force_redraw && !bar_changed && fingerprint == g_last_fingerprint)
      return;

   g_last_fingerprint = fingerprint;
   if(cur_bar != 0)
      g_last_bar_time = cur_bar;

   ClearOverlayObjects();

   int period_sec = MathMax(60, PeriodSeconds(_Period));
   datetime now_t = TimeCurrent();
   if(now_t <= 0)
      now_t = TimeLocal();
   datetime t_right = now_t + MathMax(1, InpExtendBarsRight) * period_sec;
   datetime t_plan_left = now_t - 20 * period_sec;
   string chart_base = BaseSymbol6(_Symbol);

   string meta_label = "Overlay aktif";
   int cnt_smc = 0;
   int cnt_snr = 0;
   int cnt_fvg = 0;

   for(int i = 0; i < line_count; i++)
   {
      string cols[];
      int n = StringSplit(lines[i], '\t', cols);
      if(n < 14)
         continue;

      string kind      = cols[0];
      string obj_id    = cols[1];
      string tf        = cols[3];
      string z_type    = cols[4];
      double lo        = StringToDouble(cols[5]);
      double hi        = StringToDouble(cols[6]);
      double mid       = StringToDouble(cols[7]);
      long   start_sec = StringToInteger(cols[8]);
      double score     = StringToDouble(cols[9]);
      string label     = cols[13];

      if(kind == "META")
      {
         if(InpStrictSymbolMatch && obj_id != "" && BaseSymbol6(obj_id) != chart_base)
         {
            DrawCornerInfo("XAUUSD Zone Overlay: Simbol tidak cocok (" + obj_id + " vs " + _Symbol + ")", "");
            ChartRedraw(0);
            return;
         }
         meta_label = label;
         continue;
      }

      if(kind == "SMC_ZONE")
      {
         if(!InpShowSMC || score < InpMinScore || lo <= 0.0 || hi < lo)
            continue;
         datetime t1 = (start_sec > 0 && (datetime)start_sec < now_t)
                       ? (datetime)start_sec
                       : (now_t - 80 * period_sec);
         bool is_sup = (StringFind(z_type, "SUPPLY") >= 0);
         color clr = is_sup ? InpColorSmcSupply : InpColorSmcDemand;
         string nm = StringFormat("%sSMC_%d", OBJ_PREFIX, i);
         DrawZoneRect(nm, t1, t_right, lo, hi, clr, STYLE_SOLID, 1);
         DrawZoneText(nm + "_T", t_right, hi, " " + label, clr);
         cnt_smc++;
      }
      else if(kind == "SNR_ZONE")
      {
         if(!InpShowSNR || score < InpMinScore || lo <= 0.0 || hi < lo)
            continue;
         datetime t1 = (start_sec > 0 && (datetime)start_sec < now_t)
                       ? (datetime)start_sec
                       : (now_t - 100 * period_sec);
         bool is_res = (StringFind(z_type, "RES") >= 0 || StringFind(z_type, "SUPPLY") >= 0);
         color clr = is_res ? InpColorSnrRes : InpColorSnrSup;
         string nm = StringFormat("%sSNR_%d", OBJ_PREFIX, i);
         DrawZoneRect(nm, t1, t_right, lo, hi, clr, STYLE_DASH, 1);
         DrawZoneText(nm + "_T", t_right, lo, " " + label, clr);
         cnt_snr++;
      }
      else if(kind == "FVG")
      {
         if(!InpShowFVG || score < InpMinScore || lo <= 0.0 || hi <= lo)
            continue;
         datetime t1 = (start_sec > 0 && (datetime)start_sec < now_t)
                       ? (datetime)start_sec
                       : (now_t - 60 * period_sec);
         bool is_bear = (StringFind(z_type, "BEAR") >= 0);
         color clr = is_bear ? InpColorFvgBear : InpColorFvgBull;
         string nm = StringFormat("%sFVG_%d", OBJ_PREFIX, i);
         DrawZoneRect(nm, t1, t_right, lo, hi, clr, STYLE_DOT, 1);
         DrawZoneText(nm + "_T", t_right, mid, " " + label, clr);
         cnt_fvg++;
      }
      else if(kind == "PLAN_ENTRY" || kind == "PLAN_SL" || kind == "PLAN_TP")
      {
         if(!InpShowPlanLines || lo <= 0.0)
            continue;
         color clr = (kind == "PLAN_ENTRY") ? InpColorPlanEntry
                     : ((kind == "PLAN_SL") ? InpColorPlanSL : InpColorPlanTP);
         string nm = StringFormat("%sPLN_%d", OBJ_PREFIX, i);
         DrawPlanLine(nm, t_plan_left, t_right, lo, clr, label);
      }
   }

   string line2 = StringFormat("Zones -> SMC:%d | SNR:%d | FVG:%d (Read-Only Overlay)", cnt_smc, cnt_snr, cnt_fvg);
   DrawCornerInfo(meta_label, line2);
   ChartRedraw(0);
}

//+------------------------------------------------------------------+
//| Custom indicator initialization function                         |
//+------------------------------------------------------------------+
int OnInit()
{
   g_last_fingerprint = "";
   g_last_bar_time = 0;
   EventSetTimer(MathMax(1, InpRefreshSeconds));
   RefreshOverlay(true);
   return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Timer event                                                      |
//+------------------------------------------------------------------+
void OnTimer()
{
   RefreshOverlay(false);
}

//+------------------------------------------------------------------+
//| Custom indicator iteration function                              |
//+------------------------------------------------------------------+
int OnCalculate(const int rates_total,
                const int prev_calculated,
                const datetime &time[],
                const double &open[],
                const double &high[],
                const double &low[],
                const double &close[],
                const long &tick_volume[],
                const long &volume[],
                const int &spread[])
{
   return(rates_total);
}

//+------------------------------------------------------------------+
//| Deinitialization function                                        |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   EventKillTimer();
   ClearOverlayObjects();
   ChartRedraw(0);
}
//+------------------------------------------------------------------+
