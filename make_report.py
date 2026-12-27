"""Builds the Excel data-collection report from the bot's logs and keeps a dated copy of the raw data.

Read-only for the bot: it only READS shadow.csv, shadow_pre.csv, shadow_orb.csv, data_compare.csv, journal.csv,
momentum_state.json and momentum.log, and writes into reports/. Safe to run while the bot is running.

    uv run --python 3.12 --with openpyxl --with tzdata make_report.py [data folder]
    (or double-click make_report.bat; tzdata = time zones, which Windows Python lacks)

Output:
    reports/MomentumBot_report_YYYY-MM-DD.xlsx   (one per day; re-running the same day replaces it)
    reports/data/YYYY-MM-DD/                     (copy of the raw files, so nothing is ever lost)

Every number on the Summary and By day sheets is a live Excel formula over the trade sheets, so it recalculates when
rows are filtered out, fixed or added (Excel recalculates on open). Each trade carries the rule set it ran under
(RULE_SETS below), and results are never mixed across rule sets.
"""
import csv
import datetime as dt
import json
import math
import os
import shutil
import sys
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.formatting.rule import CellIsRule, DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.workbook.properties import CalcProperties
from openpyxl.worksheet.table import Table, TableStyleInfo

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else HERE
OUT = os.path.join(SRC, "reports")
RAW_FILES = ["shadow.csv", "shadow_pre.csv", "shadow_orb.csv", "data_compare.csv", "journal.csv", "sceptic.csv", "shadow_live.csv",
             "momentum_state.json",
             "momentum.log", "manual_watchlist.txt"]
ET, MYT = ZoneInfo("America/New_York"), ZoneInfo("Asia/Kuala_Lumpur")
STRATS = ["dip", "flag", "vwap", "ema", "scalp", "halt", "dipai"]
GOAL_TRADES = 100          # trades per strategy before any rule change is judged
FIRST, LAST_ROW_MIN = 5, 5  # trade tables: header on row 4, data from row 5

# The rule sets your trades ran under, by US trading day. When you change a trading rule in settings.py, add a row to
# both lists, so the report never mixes results from different rules.
#   RULE_SETS:    (short name, first US trading day, what the rules are)
#   RULE_CHANGES: (date, what changed, why)
RULE_SETS = [
    ("default", "2026-01-01", "The rules as published: see settings.py and docs/DIP_STRATEGY.md."),
]
RULE_CHANGES = [
    ("2026-01-01", "Starting rules", "The rules as published, nothing changed yet."),
]


def rules_for(day, t_et=None):
    """The rule set in force on `day` (and at `t_et`, a naive New York time, for a set that starts mid-session)."""
    key = f"{day} {t_et:%H:%M}" if t_et else f"{day} 00:00"
    name = RULE_SETS[0][0]
    for n, start, _ in RULE_SETS:
        if key >= (start if " " in start else start + " 00:00"):
            name = n
    return name


# ---------- look (navy and gold, like the dashboard) ----------
NAVY, GOLD, BAND, GREY, MUTED = "1B2A4A", "F2C14E", "EEF2F8", "D9DEE7", "6B7280"
GREEN, RED = "1E8E3E", "C0392B"
FONT = "Arial"
F = lambda **k: Font(name=FONT, **k)
BODY, BOLD = F(size=10), F(size=10, bold=True)
HEAD, HEAD_KEY = F(size=10, bold=True, color="FFFFFF"), F(size=10, bold=True, color=NAVY)
TITLE, SUBTITLE, NOTE = F(size=16, bold=True, color=NAVY), F(size=12, bold=True, color=NAVY), F(size=9, italic=True, color=MUTED)
FILL_HEAD, FILL_KEY = PatternFill("solid", fgColor=NAVY), PatternFill("solid", fgColor=GOLD)
FILL_BAND, FILL_TILE = PatternFill("solid", fgColor=BAND), PatternFill("solid", fgColor="F7F9FC")
LINE = Border(bottom=Side(style="thin", color=GREY))
BOX = Border(*(Side(style="thin", color=GREY),) * 4)
MONEY = '+$#,##0.00;-$#,##0.00;$0.00'
RFMT = '+0.00"R";-0.00"R";0.00"R"'
PCT_NUM = '0.0"%"'          # a number that already is a percent (25.3 -> 25.3%)
PCT = "0%"                  # a fraction (0.25 -> 25%)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)

# column key -> (header, number format, width, key column?)
COLS = {
    "day": ("Day", "@", 11, True),
    "rules": ("Rules", "@", 11, True),
    "strategy": ("Strategy", "@", 9, True),
    "side": ("Side", "@", 7, True),
    "symbol": ("Symbol", "@", 8, True),
    "entry_et": ("Entry (ET)", "hh:mm", 9, True),
    "exit_et": ("Exit (ET)", "hh:mm", 9, False),
    "hold_min": ("Held (min)", "0", 8, False),
    "pnl": ("P&L $", MONEY, 10, True),
    "r": ("R", RFMT, 8, True),
    "reason": ("Exit reason", "@", 11, True),
    "rvol": ("Rel. volume", "0.0", 9, True),
    "rvol5": ("First 5-min rel. vol", "0.0", 10, True),
    "float_m": ("Float (M)", "0.0", 9, True),
    "gain_pct": ("Gain %", PCT_NUM, 8, True),
    "spread_pct": ("Spread %", "0.00", 8, True),
    "pattern": ("Pattern", "@", 12, False),
    "profile": ("Profile", "@", 8, False),
    "session": ("Session", "@", 8, False),
    "entry": ("Entry $", "0.000", 9, False),
    "stop": ("Stop $", "0.000", 9, False),
    "target": ("Target $", "0.000", 9, False),
    "exit": ("Exit $", "0.000", 9, False),
    "qty": ("Shares", "0", 7, False),
    "entry_myt": ("Entry (MYT)", "dd-mmm hh:mm", 13, False),
    "cum": ("Cum. P&L $", MONEY, 10, False),
    "dd": ("Drawdown $", MONEY, 10, False),
    "headline": ("News headline", "@", 60, False),
}
SHADOW_ORDER = ["day", "rules", "strategy", "symbol", "entry_et", "exit_et", "hold_min", "pnl", "r", "reason", "rvol", "float_m",
                "gain_pct", "spread_pct", "pattern", "entry", "stop", "target", "exit", "qty", "entry_myt", "cum", "dd",
                "headline"]
PRE_ORDER = ["day", "rules", "strategy", "symbol", "entry_et", "exit_et", "hold_min", "pnl", "r", "reason", "pattern",
             "entry", "stop", "target", "exit", "qty", "entry_myt", "cum", "dd", "headline"]

GUIDE = [
    ("R", "MOST IMPORTANT. Profit or loss in units of the risk taken (stop distance). +1R = won what was risked. "
          "Compares every strategy fairly, whatever the share count."),
    ("Rules", "The rule set the trade ran under (see the Rule changes sheet). Results are never mixed across rule sets: "
              "a change of rules starts a new count."),
    ("P&L $", "Dollars won or lost on the simulated trade (after the simulated slippage)."),
    ("Exit reason", "target / stop / stop (b/e) = break-even stop / stop (gap) = opened through the stop / time = max hold / "
                    "close = flat before the close."),
    ("Rel. volume", "Today's volume vs a normal day."),
    ("Float (M)", "Shares available to trade, in millions. Empty = unknown."),
    ("Gain %", "How far the stock was up on the day when the setup fired."),
    ("Spread %", "Bid/ask spread at entry. Wide spreads = more slippage in real trading."),
    ("Cum. P&L $ / Drawdown $", "Running P&L of that strategy under that rule set, and how far it is below its best point."),
    ("Strategy", "dip / flag / vwap / ema / scalp. Shadow mode records ALL of them, the live bot trades only one."),
    ("Summary: 95% range of R", "If the whole range is above 0R the edge is probably real; if it crosses 0 it is not proven yet."),
    ("Summary: Verdict", f"too few trades (< 30) / not proven / edge so far (range above 0) / losing (range below 0)."),
    ("Summary: Progress", f"Trades collected out of the {GOAL_TRADES} needed before judging or changing a strategy."),
    ("Gold headers", "The columns that matter most for deciding whether a strategy works."),
    ("Formulas", "Summary and By day are live formulas over the trade sheets: filter or fix a trade row and they update."),
]


# ---------- reading ----------
def read_csv(name):
    p = os.path.join(SRC, name)
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def num(v):
    try:
        x = float(v)
        return None if math.isnan(x) else x
    except (TypeError, ValueError):
        return None


def when(v, day=None):
    """An aware time from an ISO string, or from a day + 'HH:MM' New York time (the pre-market and orb files)."""
    v = str(v or "").strip()
    if not v:
        return None
    if day and len(v) <= 5 and ":" in v:
        try:
            return dt.datetime.fromisoformat(f"{day}T{v}").replace(tzinfo=ET)
        except ValueError:
            return None
    try:
        t = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def clean_trade(r, rules=None):
    day = r.get("day", "")
    t0, t1 = when(r.get("entry_time"), day), when(r.get("exit_time"), day)
    out = {k: r.get(k, "") for k in ("day", "strategy", "pattern", "symbol", "reason", "live", "headline", "side", "profile",
                                     "session")}
    for k in ("entry", "stop", "target", "exit", "qty", "pnl", "r", "rvol", "rvol5", "float_m", "gain_pct", "spread_pct"):
        out[k] = num(r.get(k))
    out["entry_et"] = t0.astimezone(ET).replace(tzinfo=None) if t0 else None
    out["rules"] = rules or rules_for(day, out["entry_et"])
    out["exit_et"] = t1.astimezone(ET).replace(tzinfo=None) if t1 else None
    out["entry_myt"] = t0.astimezone(MYT).replace(tzinfo=None) if t0 else None
    out["hold_min"] = round((t1 - t0).total_seconds() / 60) if t0 and t1 else None
    return out


# ---------- writing helpers ----------
def freeze(ws, cell):
    """Freezes the panes and puts the cursor in the scrolling pane (a cursor on A1 makes Excel show the top rows twice)."""
    ws.freeze_panes = cell
    for sel in ws.sheet_view.selection:
        sel.activeCell = sel.sqref = cell


def header(ws, row, titles, important=(), start_col=1):
    for c, (title, key) in enumerate(titles, start_col):
        cell = ws.cell(row=row, column=c, value=title)
        cell.font, cell.fill = (HEAD_KEY, FILL_KEY) if key in important else (HEAD, FILL_HEAD)
        cell.alignment = CENTER
    ws.row_dimensions[row].height = 32


def heading(ws, title, note):
    ws.sheet_view.showGridLines = False
    ws["A1"], ws["A1"].font = title, TITLE
    ws["A2"], ws["A2"].font = note, NOTE
    ws.row_dimensions[1].height = 24


def pnl_colors(ws, ref):
    ws.conditional_formatting.add(ref, CellIsRule(operator="greaterThan", formula=["0"], font=F(size=10, color=GREEN)))
    ws.conditional_formatting.add(ref, CellIsRule(operator="lessThan", formula=["0"], font=F(size=10, color=RED)))


def q(sheet):
    return "'" + sheet.replace("'", "''") + "'"


class TradeSheet:
    """A trade table: one row per trade, an Excel table with filters, and the column ranges for formulas."""

    def __init__(self, wb, name, title, note, trades, order, group="strategy"):
        need = {"day", "rules", group, "symbol", "entry_et", "pnl", "r", "cum", "dd"}
        order = [k for k in order if k in need or any(t.get(k) not in (None, "") for t in trades)]
        self.name, self.order = name, order
        ws = self.ws = wb.create_sheet(name)
        heading(ws, title, note)
        header(ws, 4, [(COLS[k][0], k) for k in order], important={k for k in order if COLS[k][3]})
        trades = sorted(trades, key=lambda t: (t["day"], t["entry_et"] or dt.datetime.min))
        self.n = len(trades)
        self.last = FIRST + max(self.n, 1) - 1
        L = self.col
        for i, t in enumerate(trades):
            r = FIRST + i
            for c, k in enumerate(order, 1):
                if k == "cum":
                    v = f"=SUMIFS(${L('pnl')}${FIRST}:{L('pnl')}{r},${L(group)}${FIRST}:{L(group)}{r},{L(group)}{r}," \
                        f"${L('rules')}${FIRST}:{L('rules')}{r},{L('rules')}{r})"
                elif k == "dd":
                    v = f"={L('cum')}{r}-MAX(0,_xlfn.MAXIFS(${L('cum')}${FIRST}:{L('cum')}{r},${L(group)}${FIRST}:{L(group)}{r}," \
                        f"{L(group)}{r},${L('rules')}${FIRST}:{L('rules')}{r},{L('rules')}{r}))"
                else:
                    v = t.get(k)
                    if k == "live" and v != "":
                        v = "yes" if str(v).lower() == "true" else "no"
                cell = ws.cell(row=r, column=c, value=v)
                cell.number_format, cell.font = COLS[k][1], BODY
        for c, k in enumerate(order, 1):
            ws.column_dimensions[get_column_letter(c)].width = COLS[k][2] + 2     # room for the filter arrow
        freeze(ws, "E5")
        if self.n:
            tab = Table(displayName=name.replace(" ", "_").replace("-", "_"), ref=f"A4:{get_column_letter(len(order))}{self.last}")
            tab.tableStyleInfo = TableStyleInfo(name="TableStyleLight1", showRowStripes=True)
            ws.add_table(tab)
            for k in ("pnl", "r", "cum", "dd"):
                if k in order:
                    pnl_colors(ws, f"{L(k)}{FIRST}:{L(k)}{self.last}")
        else:
            ws.cell(row=FIRST, column=1, value="No trades recorded yet.").font = NOTE

    def col(self, key):
        return get_column_letter(self.order.index(key) + 1)

    def rng(self, key):
        c = self.col(key)
        return f"{q(self.name)}!${c}${FIRST}:${c}${self.last}"


# ---------- Summary ----------
SUM_COLS = [("Strategy", "name"), ("Trades", "n"), ("Wins", "wins"), ("Win %", "win"), ("Total P&L $", "pnl"),
            ("Avg R", "avg"), ("95% low", "lo"), ("95% high", "hi"), ("Verdict", "verdict"), ("Profit factor", "pf"),
            ("Max drawdown $", "dd"), ("Best $", "best"), ("Worst $", "worst"), (f"Progress to {GOAL_TRADES}", "prog")]
SUM_FMT = {"n": "0", "wins": "0", "win": PCT, "pnl": MONEY, "avg": RFMT, "lo": RFMT, "hi": RFMT, "pf": "0.00", "dd": MONEY,
           "best": MONEY, "worst": MONEY, "prog": PCT}


def summary_block(ws, row, title, sheet, names, rules, group="strategy"):
    """Per-strategy formulas over `sheet` for one rule set. Returns (next free row, first data row, last data row)."""
    ws.cell(row=row, column=1, value=title).font = SUBTITLE
    header(ws, row + 1, SUM_COLS, important={"n", "avg", "lo", "hi", "verdict"})
    r = first = row + 2
    G, R, P, RU, DD = (sheet.rng(k) for k in (group, "r", "pnl", "rules", "dd"))
    for name in names + ["ALL"]:
        g = "*" if name == "ALL" else name
        crit = f'{G},"{g}",{RU},"{rules}"'
        cond = (f'({RU}="{rules}")' if name == "ALL" else f'({G}="{name}")*({RU}="{rules}")')
        n = f"B{r}"
        f = {"n": f"=COUNTIFS({crit})",
             "wins": f'=COUNTIFS({crit},{P},">0")',
             "win": f'=IF({n}=0,"",C{r}/{n})',
             "pnl": f"=SUMIFS({P},{crit})",
             "avg": f'=IF({n}=0,"",AVERAGEIFS({R},{crit}))',
             "lo": f'=IF({n}<2,"",F{r}-1.96*SQRT(SUMPRODUCT({cond}*({R}-F{r})^2)/({n}-1))/SQRT({n}))',
             "hi": f'=IF({n}<2,"",F{r}+1.96*SQRT(SUMPRODUCT({cond}*({R}-F{r})^2)/({n}-1))/SQRT({n}))',
             "verdict": f'=IF({n}<30,"too few trades",IF(G{r}>0,"edge so far",IF(H{r}<0,"losing","not proven")))',
             "pf": f'=IFERROR(SUMIFS({P},{crit},{P},">0")/-SUMIFS({P},{crit},{P},"<0"),"")',
             "dd": f'=IF({n}=0,"",MIN(0,_xlfn.MINIFS({DD},{crit})))',
             "best": f'=IF({n}=0,"",_xlfn.MAXIFS({P},{crit}))',
             "worst": f'=IF({n}=0,"",_xlfn.MINIFS({P},{crit}))',
             "prog": f"=MIN({n}/{GOAL_TRADES},1)"}
        ws.cell(row=r, column=1, value=name).font = BOLD
        for c, (_, k) in enumerate(SUM_COLS[1:], 2):
            cell = ws.cell(row=r, column=c, value=f[k])
            cell.number_format, cell.font = SUM_FMT.get(k, "General"), BOLD if name == "ALL" else BODY
            cell.alignment = Alignment(horizontal="center")
        for c in range(1, len(SUM_COLS) + 1):
            ws.cell(row=r, column=c).border = LINE
            if name == "ALL":
                ws.cell(row=r, column=c).fill = FILL_BAND
        r += 1
    last = r - 1
    for k in ("pnl", "avg", "lo", "hi", "dd", "best", "worst"):
        c = get_column_letter([x for _, x in SUM_COLS].index(k) + 1)
        pnl_colors(ws, f"{c}{first}:{c}{last}")
    v = get_column_letter([x for _, x in SUM_COLS].index("verdict") + 1)
    for word, color in (("edge so far", GREEN), ("losing", RED), ("not proven", "B7791F"), ("too few trades", MUTED)):
        ws.conditional_formatting.add(f"{v}{first}:{v}{last}", CellIsRule(operator="equal", formula=[f'"{word}"'],
                                                                           font=F(size=10, bold=True, color=color)))
    p = get_column_letter(len(SUM_COLS))
    ws.conditional_formatting.add(f"{p}{first}:{p}{last}",
                                  DataBarRule(start_type="num", start_value=0, end_type="num", end_value=1, color="5B8DEF"))
    return r + 1, first, last - 1


def tile(ws, col, label, formula, fmt, note):
    c = get_column_letter(col)
    c2 = get_column_letter(col + 2)
    for rr in (4, 5, 6):
        ws.merge_cells(f"{c}{rr}:{c2}{rr}")
    ws[f"{c}4"], ws[f"{c}5"], ws[f"{c}6"] = label, formula, note
    ws[f"{c}4"].font, ws[f"{c}5"].font, ws[f"{c}6"].font = F(size=9, bold=True, color=MUTED), F(size=18, bold=True, color=NAVY), NOTE
    ws[f"{c}5"].number_format = fmt
    for rr in (4, 5, 6):
        ws[f"{c}{rr}"].alignment = Alignment(horizontal="center", vertical="center")
        for cc in range(col, col + 3):
            ws.cell(row=rr, column=cc).fill = FILL_TILE
    ws.row_dimensions[5].height = 30


def summary_sheet(ws, now, shadow, pre, state):
    heading(ws, "MomentumTrade bot: data collection report",
            f"Made {now:%Y-%m-%d %H:%M} Malaysia time. Paper only, not financial advice. Shadow trades are simulated. "
            f"Judge a strategy only after {GOAL_TRADES} trades, and only if its whole 95% range of R is above 0.")
    used = [n for n, _, _ in reversed(RULE_SETS) if any(t["rules"] == n for t in shadow.trades)]
    cur = used[0] if used else RULE_SETS[-1][0]
    P, RU = shadow.rng("pnl"), shadow.rng("rules")
    real = round(sum(num(h.get("pnl")) or 0 for h in (state.get("kill") or {}).get("history") or []), 2)
    tile(ws, 1, f"SHADOW TRADES ({cur})", f'=COUNTIFS({RU},"{cur}")', "0", "regular hours, all strategies")
    tile(ws, 4, "AVERAGE R", f'=IFERROR(AVERAGEIFS({shadow.rng("r")},{RU},"{cur}"),"-")', RFMT, f"per trade, {cur}")
    tile(ws, 7, "SHADOW P&L", f'=SUMIFS({P},{RU},"{cur}")', MONEY, f"simulated dollars, {cur}")
    tile(ws, 10, "REAL PAPER P&L", real, MONEY, "paper account, finished trades")
    row, chart_first, chart_last = 8, None, None
    for i, name in enumerate(used):
        title = f"Shadow trades, rules {name}" + ("  (CURRENT)" if name == RULE_SETS[-1][0] else "")
        names = [x for x in STRATS if any(t["strategy"] == x and t["rules"] == name for t in shadow.trades)]
        row, f0, f1 = summary_block(ws, row, title, shadow, names, name)
        if i == 0:
            chart_first, chart_last = f0, f1
    if not used:
        ws.cell(row=row, column=1, value="No shadow trades yet.").font = NOTE
        row += 2
    if pre.trades:
        names = [x for x in STRATS if any(t["strategy"] == x and t["rules"] == cur for t in pre.trades)]
        row, _, _ = summary_block(ws, row, f"Pre-market shadow, rules {cur} (data only, do not trade)", pre, names, cur)
    for c, w in enumerate([12, 8, 7, 8, 12, 9, 10, 10, 15, 10, 13, 10, 10, 14], 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    if chart_first:
        ch = BarChart()
        ch.type, ch.style, ch.title = "col", 10, f"Average R per strategy ({cur})"
        ch.y_axis.title, ch.y_axis.numFmt, ch.legend = "R per trade", "0.0", None
        ch.add_data(Reference(ws, min_col=6, min_row=chart_first, max_row=chart_last), titles_from_data=False)
        ch.set_categories(Reference(ws, min_col=1, min_row=chart_first, max_row=chart_last))
        ch.height, ch.width = 6.5, 14
        ws.add_chart(ch, f"A{row}")
    freeze(ws, "A8")


def by_day_sheet(wb, shadow, pre, days):
    ws = wb.create_sheet("By day")
    heading(ws, "P&L per trading day", "Simulated dollars, live formulas over the trade sheets. A day's rule set is in column B.")
    active = [x for x in STRATS if any(t["strategy"] == x for t in shadow.trades)]
    cols = [("Day", "day"), ("Rules", "rules")] + [(x, x) for x in active] + [("All strategies", "all"), ("Trades", "n")]
    if pre.trades:
        cols.append(("Pre-market", "pre"))
    header(ws, 4, cols, important={"all", "n"})
    G, P, D = shadow.rng("strategy"), shadow.rng("pnl"), shadow.rng("day")
    for i, d in enumerate(days):
        r = FIRST + i
        ws.cell(row=r, column=1, value=d).font = BOLD
        used = sorted({t["rules"] for t in shadow.trades + pre.trades if t["day"] == d}) or [rules_for(d)]
        ws.cell(row=r, column=2, value=" + ".join(used)).font = BODY
        for c, s in enumerate(active, 3):
            ws.cell(row=r, column=c, value=f'=SUMIFS({P},{D},$A{r},{G},"{s}")')
        c = len(active) + 3
        ws.cell(row=r, column=c, value=f"=SUMIFS({P},{D},$A{r})")
        ws.cell(row=r, column=c + 1, value=f"=COUNTIFS({D},$A{r})").number_format = "0"
        if pre.trades:
            ws.cell(row=r, column=c + 2, value=f'=SUMIFS({pre.rng("pnl")},{pre.rng("day")},$A{r})')
        for cc in range(3, len(cols) + 1):
            cell = ws.cell(row=r, column=cc)
            cell.font = BODY
            if cc != c + 1:
                cell.number_format = MONEY
        for cc in range(1, len(cols) + 1):
            ws.cell(row=r, column=cc).border = LINE
            if i % 2:
                ws.cell(row=r, column=cc).fill = FILL_BAND
    last = FIRST + max(len(days), 1) - 1
    if days:
        pnl_colors(ws, f"C{FIRST}:{get_column_letter(len(cols))}{last}")
    else:
        ws.cell(row=FIRST, column=1, value="No days recorded yet.").font = NOTE
    for c, w in enumerate([12, 18] + [10] * len(active) + [14, 8, 12], 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    freeze(ws, "C5")


def simple_table(wb, name, title, note, rows, cols, fmts, important=(), widths=None):
    ws = wb.create_sheet(name)
    heading(ws, title, note)
    if rows:                                             # no column that is empty on every row
        keep = [i for i, (_, k) in enumerate(cols) if any(r.get(k) not in (None, "") for r in rows)]
        cols = [cols[i] for i in keep]
        widths = [widths[i] for i in keep] if widths else None
    header(ws, 4, cols, important=set(important))
    for i, row in enumerate(rows):
        for c, (_, k) in enumerate(cols, 1):
            cell = ws.cell(row=FIRST + i, column=c, value=row.get(k))
            cell.number_format, cell.font = fmts.get(k, "@"), BODY
            cell.alignment = Alignment(wrap_text=k in ("what", "why"), vertical="top")
    if rows:
        tab = Table(displayName=name.replace(" ", "_"), ref=f"A4:{get_column_letter(len(cols))}{FIRST + len(rows) - 1}")
        tab.tableStyleInfo = TableStyleInfo(name="TableStyleLight1", showRowStripes=True)
        ws.add_table(tab)
    else:
        ws.cell(row=FIRST, column=1, value="Nothing recorded yet.").font = NOTE
    for c, w in enumerate(widths or [12] * len(cols), 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    freeze(ws, "A5")
    return ws


def paper_sheet(wb, journal, state):
    rows = []
    for j in journal:
        t = when(j.get("time"))
        row = dict(j, time=t.astimezone(ET).replace(tzinfo=None) if t else j.get("time"))
        for k in ("qty", "limit", "stop", "target", "rvol", "float_m", "gain_pct", "spread_pct", "day_pnl", "entry_fill", "exit",
                  "pnl", "r", "hold_min", "mae_r", "mfe_r", "mae_pct", "mfe_pct", "mae_min", "mfe_min"):
            row[k] = num(j.get(k))
        rows.append(row)
    cols = [("Time (ET)", "time"), ("Type", "type"), ("Strategy", "strategy"), ("Symbol", "symbol"), ("Shares", "qty"),
            ("Limit $", "limit"), ("Stop $", "stop"), ("Target $", "target"), ("Entry fill $", "entry_fill"), ("Exit $", "exit"),
            ("Trade P&L $", "pnl"), ("R", "r"), ("Exit reason", "reason"), ("Held min", "hold_min"),
            ("Worst R (MAE)", "mae_r"), ("Best R (MFE)", "mfe_r"), ("Worst %", "mae_pct"), ("Best %", "mfe_pct"),
            ("Worst at min", "mae_min"), ("Best at min", "mfe_min"),
            ("Rel. volume", "rvol"), ("Float (M)", "float_m"),
            ("Gain %", "gain_pct"), ("Spread %", "spread_pct"), ("Day P&L $", "day_pnl"), ("News headline", "headline")]
    fmts = {"qty": "0", "limit": "0.000", "stop": "0.000", "target": "0.000", "rvol": "0.0", "float_m": "0.0",
            "gain_pct": PCT_NUM, "spread_pct": "0.00", "day_pnl": MONEY, "time": "yyyy-mm-dd hh:mm",
            "entry_fill": "0.000", "exit": "0.000", "pnl": MONEY, "r": RFMT, "hold_min": "0",
            "mae_r": RFMT, "mfe_r": RFMT, "mae_pct": "0.00", "mfe_pct": "0.00", "mae_min": "0", "mfe_min": "0"}
    ws = simple_table(wb, "Paper orders", "Real paper-account activity",
                      "ENTRY, EXIT and DAY rows from journal.csv. Finished-trade results are also below, from "
                      "the bot's kill-switch history (momentum_state.json). Times in US Eastern. Worst / Best (MAE / MFE): "
                      "lowest low and highest high of the 1-min bars from the entry minute to the exit minute "
                      "vs the fill, in R and %, and minutes after entry; approximate (whole first and last minute).", rows, cols, fmts,
                      important={"type", "symbol", "day_pnl", "pnl", "r"},
                      widths=[17, 12, 9, 8, 7, 9, 9, 9, 10, 9, 11, 8, 13, 9, 9, 9, 8, 8, 8, 8, 9, 9, 8, 8, 10, 60])
    hist = (state.get("kill") or {}).get("history") or []
    r = FIRST + max(len(rows), 1) + 1
    ws.cell(row=r, column=1, value="Finished paper trades").font = SUBTITLE
    header(ws, r + 1, [("Day", "day"), ("Symbol", "sym"), ("P&L $", "pnl")], important={"pnl"})
    for i, h in enumerate(hist):
        ws.cell(row=r + 2 + i, column=1, value=h.get("day")).font = BODY
        ws.cell(row=r + 2 + i, column=2, value=h.get("sym")).font = BODY
        c = ws.cell(row=r + 2 + i, column=3, value=num(h.get("pnl")))
        c.number_format, c.font = MONEY, BODY
    if hist:
        pnl_colors(ws, f"C{r + 2}:C{r + 1 + len(hist)}")
    else:
        ws.cell(row=r + 2, column=1, value="None yet.").font = NOTE


def real_trades(journal, state):
    """One row per real paper entry. Result from the journal's EXIT row; older trades get the P&L from
    the kill-switch history and an approximate R from the planned limit and stop."""
    exits, hist = {}, {}
    for j in journal:
        t = when(j.get("time"))
        if j.get("type") == "EXIT" and t:
            exits.setdefault((t.astimezone(ET).date().isoformat(), j.get("symbol")), []).append(j)
    for h in (state.get("kill") or {}).get("history") or []:
        hist.setdefault((h.get("day"), h.get("sym")), []).append(num(h.get("pnl")))
    out = []
    for j in journal:
        t0 = when(j.get("time"))
        if not str(j.get("type", "")).startswith("ENTRY") or not t0:
            continue
        day, sym = t0.astimezone(ET).date().isoformat(), j.get("symbol")
        x = {"day": day, "symbol": sym, "t0": t0, "entry_et": t0.astimezone(ET).replace(tzinfo=None),
             "strategy": j.get("strategy"), "headline": j.get("headline"), "pnl": None, "r": None, "reason": "",
             "hold_min": None, "exact": False}
        ex, old = exits.get((day, sym)) or [], hist.get((day, sym)) or []
        if ex:                                            # finished trades of that stock and day, in order
            e = ex.pop(0)
            if old:
                old.pop(0)
            x.update(pnl=num(e.get("pnl")), r=num(e.get("r")), reason=e.get("reason", ""), hold_min=num(e.get("hold_min")),
                     exact=True)
        elif old:
            pnl = old.pop(0)
            risk = (num(j.get("qty")) or 0) * ((num(j.get("limit")) or 0) - (num(j.get("stop")) or 0))
            x.update(pnl=pnl, r=round(pnl / risk, 2) if pnl is not None and risk > 0 else None)
        out.append(x)
    return out


def daily_review_sheet(wb, journal, state, shadow, mirror, labels):
    """The daily judge: every real trade with its result, the rule-book result of the same entry (shadow_live.csv),
    the AI news label and a one-line reading; then the shadow dip setups the real bot did not take, and a day total."""
    lab = {}
    for l in labels:
        lab.setdefault((l.get("day"), l.get("symbol")), l)           # the day's first label is enough for a reading
    twin = {(t["day"], t["symbol"]): t for t in mirror}
    sdip = {}
    for t in shadow:
        if t["strategy"] == "dip":
            sdip.setdefault((t["day"], t["symbol"]), t)
    said = {"stop": "hit the stop", "stop (gap)": "gapped through the stop", "stop (b/e)": "reached +1R, then fell back to "
            "break-even", "target": "hit the target", "time": "time limit", "close": "closed before the bell"}
    real, rows = real_trades(journal, state), []
    for x in real:
        k = (x["day"], x["symbol"])
        book, same = (twin[k], True) if k in twin else (sdip.get(k), False)
        if book and not same and book["entry_et"] and abs((book["entry_et"] - x["entry_et"]).total_seconds()) <= 120:
            same = True                                   # before the mirror existed: a shadow dip entry in the same minute
        why = []
        if x["pnl"] is None:
            why.append("No result recorded (order not filled, or still open).")
        else:
            size = x["r"] if x["r"] is not None else x["pnl"] / 10        # about break-even = within 0.15R
            why.append(("Won" if size > 0.15 else "Lost" if size < -0.15 else "About break-even")
                       + (f": {said.get(x['reason'], x['reason'])}" if x["reason"] else "")
                       + (f" after {x['hold_min']:.0f} min." if x["hold_min"] is not None else "."))
            if not x["exact"]:
                why.append("No exit detail (before exit logging); R is approximate.")
        if book and same and x["r"] is not None and book["r"] is not None:
            d = x["r"] - book["r"]
            why.append("Real result matched the rule book." if abs(d) < 0.3 else
                       f"Real was {abs(d):.2f}R {'better' if d > 0 else 'worse'} than the rule book (fill or exit price).")
        elif book and not same:
            why.append("Rule-book column is the shadow dip trade of this stock at ANOTHER time, not the same entry.")
        rows.append({"day": x["day"], "kind": "real trade", "symbol": x["symbol"], "entry_et": x["entry_et"], "pnl": x["pnl"],
                     "r": x["r"], "reason": x["reason"], "hold_min": x["hold_min"], "book_r": book["r"] if book else None,
                     "book_reason": book["reason"] if book else "", "label": (lab.get(k) or {}).get("category", ""),
                     "why": " ".join(why), "headline": x["headline"]})
    took = {(x["day"], x["symbol"]) for x in real}
    days = sorted({x["day"] for x in real} | {t["day"] for t in shadow if t["strategy"] == "dip"})
    for t in shadow:
        k = (t["day"], t["symbol"])
        if t["strategy"] != "dip" or k in took:
            continue
        why = ("No company headline: the real bot needs one, the shadow record does not." if not t.get("headline") else
               "Had news, not taken for real: kill switch, daily limit, pause, one position at a time, or the price moved "
               "between the two checks.")
        rows.append({"day": t["day"], "kind": "shadow only", "symbol": t["symbol"], "entry_et": t["entry_et"], "book_r": t["r"],
                     "book_reason": t["reason"], "label": (lab.get(k) or {}).get("category", ""), "why": why,
                     "headline": t.get("headline")})
    for d in days:
        mine = [x for x in real if x["day"] == d and x["pnl"] is not None]
        sh = [t for t in shadow if t["strategy"] == "dip" and t["day"] == d]
        rows.append({"day": d, "kind": "DAY TOTAL", "symbol": f"{len(mine)} real", "pnl": sum(x["pnl"] for x in mine) if mine else None,
                     "r": sum(x["r"] or 0 for x in mine) if mine else None,
                     "book_r": sum(t["r"] or 0 for t in sh) if sh else None,
                     "why": f"{len(mine)} real trades, {sum(x['pnl'] > 0 for x in mine)} won. Shadow dip: {len(sh)} trades, "
                            f"{sum((t['r'] or 0) > 0 for t in sh)} won, {sum(t['r'] or 0 for t in sh):+.2f}R in total "
                            "(shadow also takes no-news stocks and ignores the kill switch)."})
    order = {"real trade": 0, "shadow only": 1, "DAY TOTAL": 2}
    rows.sort(key=lambda r: (r["day"], order[r["kind"]], r.get("entry_et") or dt.datetime.min))
    rows.sort(key=lambda r: r["day"], reverse=True)       # newest day first, the order inside a day kept
    cols = [("Day", "day"), ("What", "kind"), ("Symbol", "symbol"), ("Entry (ET)", "entry_et"), ("Real P&L $", "pnl"),
            ("Real R", "r"), ("Real exit", "reason"), ("Held min", "hold_min"), ("Rule-book R", "book_r"),
            ("Rule-book exit", "book_reason"), ("AI news label", "label"), ("Reading", "why"), ("Headline at entry", "headline")]
    fmts = {"entry_et": "yyyy-mm-dd hh:mm", "pnl": MONEY, "r": RFMT, "book_r": RFMT, "hold_min": "0"}
    ws = simple_table(wb, "Daily review", "Daily review: what traded and why it won or lost",
                      "Real trade = a paper order. Rule-book R = the same entry replayed by the rules (shadow_live.csv), "
                      "so a gap between Real R and Rule-book R is fill or exit quality, not the strategy. "
                      "Shadow only = a dip setup the shadow record took and the real bot did not. Newest day first.",
                      rows, cols, fmts, important={"pnl", "r", "why"}, widths=[12, 12, 9, 17, 11, 9, 13, 9, 11, 13, 16, 70, 60])
    for c in range(1, ws.max_column + 1):                 # simple_table drops empty columns, so find the number columns
        if rows and ws.cell(row=4, column=c).value in ("Real P&L $", "Real R", "Rule-book R"):
            L = get_column_letter(c)
            pnl_colors(ws, f"{L}{FIRST}:{L}{FIRST + len(rows) - 1}")
    return len(rows)


def news_labels_sheet(wb, labels, shadow, journal, state):
    """AI news labels (sceptic.csv, log only) joined to the trades of the same stock and day. Shadow dip trades have a
    full result; real paper trades get P&L from the kill-switch history and R from the journal's entry and stop."""
    by = {}
    for l in labels:
        t = when(l.get("time"))
        if t:
            by.setdefault((l.get("day"), l.get("symbol")), []).append((t, l))
    first_day = min((d for d, _ in by), default=None)

    def label_for(day, sym, t_entry, headline):
        ls = sorted(by.get((day, sym), []), key=lambda x: x[0])
        if not ls:
            return {"category": "(no news)" if not headline else "(not labelled)"}
        before = [l for t, l in ls if not t_entry or t <= t_entry + dt.timedelta(minutes=2)]
        return (before or [ls[0][1]])[-1]                 # the newest label known at the entry (else the day's first)

    rows = []
    for t in shadow:
        if t["strategy"] != "dip" or not first_day or t["day"] < first_day:
            continue
        t0 = t["entry_et"].replace(tzinfo=ET) if t["entry_et"] else None
        l = label_for(t["day"], t["symbol"], t0, t.get("headline"))
        rows.append({"source": "shadow", "day": t["day"], "symbol": t["symbol"], "entry_et": t["entry_et"], "r": t["r"],
                     "pnl": t["pnl"], "category": l.get("category"), "real_catalyst": l.get("real_catalyst", ""),
                     "explains_move": l.get("explains_move", ""), "why": l.get("reason", ""), "headline": t.get("headline")})
    for x in real_trades(journal, state):
        if not first_day or x["day"] < first_day:
            continue
        l = label_for(x["day"], x["symbol"], x["t0"], x["headline"])
        rows.append({"source": "real", "day": x["day"], "symbol": x["symbol"], "entry_et": x["entry_et"], "r": x["r"],
                     "pnl": x["pnl"], "category": l.get("category"), "real_catalyst": l.get("real_catalyst", ""),
                     "explains_move": l.get("explains_move", ""), "why": l.get("reason", ""), "headline": x["headline"]})
    rows.sort(key=lambda r: (r["entry_et"] or dt.datetime.min, r["source"]))

    ws = wb.create_sheet("News labels")
    heading(ws, "AI news labels (log only)",
            "The AI (Groq gpt-oss-120b) sorts each candidate's news into a category. The bot never uses it: this sheet only shows "
            "which news types win. Shadow = dip shadow trades. Real = paper orders (R is approximate: journal entry and stop). "
            "Judge nothing under about 30 trades per category.")
    cols = [("News category", "category"), ("Shadow trades", "sn"), ("Shadow wins", "sw"), ("Shadow avg R", "sr"),
            ("Shadow P&L $", "sp"), ("Real trades", "rn"), ("Real wins", "rw"), ("Real avg R", "rr"), ("Real P&L $", "rp")]
    header(ws, 4, cols, important={"category", "sr", "rr"})
    cats = {}
    for r in rows:
        cats.setdefault(r["category"] or "(not labelled)", {"shadow": [], "real": []})[r["source"]].append(r)
    fm = {"sn": "0", "sw": "0", "sr": RFMT, "sp": MONEY, "rn": "0", "rw": "0", "rr": RFMT, "rp": MONEY}
    line = FIRST
    for cat, g in sorted(cats.items(), key=lambda kv: -(len(kv[1]["shadow"]) + len(kv[1]["real"]))):
        vals = {"category": cat}
        for p, k in (("s", "shadow"), ("r", "real")):
            done = [x for x in g[k] if x["r"] is not None]
            vals.update({p + "n": len(g[k]), p + "w": sum(x["r"] > 0 for x in done),
                         p + "r": sum(x["r"] for x in done) / len(done) if done else None,
                         p + "p": sum(x["pnl"] or 0 for x in done) if done else None})
        for c, (_, k) in enumerate(cols, 1):
            cell = ws.cell(row=line, column=c, value=vals.get(k))
            cell.number_format, cell.font = fm.get(k, "@"), BODY
        line += 1
    if not rows:
        ws.cell(row=line, column=1, value="No labelled trades yet."
                if labels else "Nothing recorded yet: sceptic.csv appears after the bot's first session with labels on.").font = NOTE
        line += 1
    line += 1
    ws.cell(row=line, column=1, value="Every trade with its label").font = SUBTITLE
    dcols = [("Source", "source"), ("Day", "day"), ("Symbol", "symbol"), ("Entry (ET)", "entry_et"), ("R", "r"), ("P&L $", "pnl"),
             ("News category", "category"), ("Real catalyst", "real_catalyst"), ("Explains move", "explains_move"),
             ("AI reason", "why"), ("Headline at entry", "headline")]
    header(ws, line + 1, dcols, important={"category", "r"})
    dfm = {"entry_et": "yyyy-mm-dd hh:mm", "r": RFMT, "pnl": MONEY}
    for i, r in enumerate(rows):
        for c, (_, k) in enumerate(dcols, 1):
            v = r.get(k)
            cell = ws.cell(row=line + 2 + i, column=c, value=str(v) if isinstance(v, bool) else v)
            cell.number_format, cell.font = dfm.get(k, "@"), BODY
    if rows:
        pnl_colors(ws, f"E{line + 2}:F{line + 1 + len(rows)}")
    for c, w in enumerate([17, 13, 12, 17, 13, 12, 17, 12, 13, 60, 70], 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    freeze(ws, "A5")
    return len(rows)


def data_quality_sheet(wb, rows):
    for r in rows:
        for k in ("alpaca_bars", "moomoo_bars", "alpaca_missing", "alpaca_vol", "moomoo_vol", "close_diff_max_pct",
                  "alpaca_spread_pct", "moomoo_spread_pct"):
            r[k] = num(r.get(k))
    cols = [("Time (ET)", "time"), ("Symbol", "symbol"), ("Alpaca bars", "alpaca_bars"), ("Moomoo bars", "moomoo_bars"),
            ("Minutes missing on Alpaca", "alpaca_missing"), ("Alpaca volume", "alpaca_vol"), ("Moomoo volume", "moomoo_vol"),
            ("Max close difference %", "close_diff_max_pct"), ("Alpaca spread %", "alpaca_spread_pct"),
            ("Moomoo spread %", "moomoo_spread_pct")]
    fmts = {k: "0" for k in ("alpaca_bars", "moomoo_bars", "alpaca_missing")}
    fmts.update(alpaca_vol="#,##0", moomoo_vol="#,##0", close_diff_max_pct="0.000", alpaca_spread_pct="0.00", moomoo_spread_pct="0.00")
    simple_table(wb, "Data quality", "Alpaca IEX vs Moomoo, same stocks (data_compare.csv)",
                 "Logged only while DATA_SOURCE is \"alpaca\" with DATA_COMPARE on (at most once per stock every 5 minutes). "
                 "Empty while the bot runs on Moomoo data.", rows, cols, fmts,
                 important={"alpaca_missing", "close_diff_max_pct"}, widths=[17, 9, 10, 10, 13, 13, 13, 13, 11, 11])


def rules_sheet(wb):
    rows = [{"when": w, "what": a, "why": b} for w, a, b in RULE_CHANGES]
    ws = simple_table(wb, "Rule changes", "What changed and when",
                      "Trades are tagged with the rule set of their trading day; the Summary never mixes rule sets.",
                      rows, [("When", "when"), ("What changed", "what"), ("Why", "why")], {}, important={"what"},
                      widths=[22, 52, 80])
    r = FIRST + len(rows) + 2
    ws.cell(row=r, column=1, value="Rule sets").font = SUBTITLE
    header(ws, r + 1, [("Rule set", "n"), ("From (New York)", "d"), ("Small-cap rules", "x")], important={"n"})
    for i, (n, d, x) in enumerate(RULE_SETS):
        for c, v in enumerate((n, d, x), 1):
            cell = ws.cell(row=r + 2 + i, column=c, value=v)
            cell.font, cell.alignment = (BOLD if c == 1 else BODY), Alignment(wrap_text=True, vertical="top")


def guide_sheet(wb):
    ws = wb.create_sheet("Guide")
    heading(ws, "What the columns mean", "Gold headers mark the columns that matter most.")
    header(ws, 4, [("Column", "c"), ("Meaning", "m")])
    for i, (k, v) in enumerate(GUIDE):
        ws.cell(row=FIRST + i, column=1, value=k).font = BOLD
        cell = ws.cell(row=FIRST + i, column=2, value=v)
        cell.font, cell.alignment = BODY, Alignment(wrap_text=True, vertical="top")
        for c in (1, 2):
            ws.cell(row=FIRST + i, column=c).border = LINE
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 110


def archive_raw(stamp):
    dest = os.path.join(OUT, "data", stamp)
    os.makedirs(dest, exist_ok=True)
    copied = []
    for name in RAW_FILES:
        p = os.path.join(SRC, name)
        if os.path.exists(p):
            shutil.copy2(p, os.path.join(dest, name))
            copied.append(name)
    return dest, copied


def main():
    now = dt.datetime.now(MYT)
    stamp = now.strftime("%Y-%m-%d")
    os.makedirs(OUT, exist_ok=True)
    shadow = [t for t in map(clean_trade, read_csv("shadow.csv"))]
    pre = [t for t in map(clean_trade, read_csv("shadow_pre.csv"))]
    compare = read_csv("data_compare.csv")
    journal = read_csv("journal.csv")
    try:
        with open(os.path.join(SRC, "momentum_state.json"), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}

    wb = Workbook()
    wb.calculation = CalcProperties(fullCalcOnLoad=True)          # formulas have no cached values: Excel computes on open
    summary = wb.active
    summary.title = "Summary"
    sh = TradeSheet(wb, "Shadow trades", "Shadow trades, regular hours",
                    "Every setup each strategy would have traded (no orders). Times in US Eastern. Sorted by time.",
                    shadow, SHADOW_ORDER)
    pr = TradeSheet(wb, "Pre-market shadow", "Pre-market shadow, 8:00-9:28 ET",
                    "Replays on 16-minute-old full-market bars. Never traded. Times in US Eastern.", pre, PRE_ORDER)
    sh.trades, pr.trades = shadow, pre
    summary_sheet(summary, now, sh, pr, state)
    days = sorted({t["day"] for t in shadow + pre if t["day"]})
    by_day_sheet(wb, sh, pr, days)
    wb.move_sheet("By day", offset=-(len(wb.sheetnames) - 2))
    if not pre:
        del wb["Pre-market shadow"]                      # only built for the formulas: nothing to show yet
    paper_sheet(wb, journal, state)
    labels = read_csv("sceptic.csv")
    mirror = list(map(clean_trade, read_csv("shadow_live.csv")))
    daily_review_sheet(wb, journal, state, shadow, mirror, labels)
    news_labels_sheet(wb, labels, shadow, journal, state)
    if compare:
        data_quality_sheet(wb, compare)
    rules_sheet(wb)
    guide_sheet(wb)
    for ws in wb.worksheets:
        ws.sheet_properties.tabColor = GOLD if ws.title == "Summary" else NAVY

    path = os.path.join(OUT, f"MomentumBot_report_{stamp}.xlsx")
    try:
        wb.save(path)
    except PermissionError:
        path = os.path.join(OUT, f"MomentumBot_report_{now:%Y-%m-%d_%H%M}.xlsx")   # the day's report is open in Excel
        wb.save(path)
    dest, copied = archive_raw(stamp)
    print(f"Report: {path}")
    print(f"  shadow trades {len(shadow)}, pre-market {len(pre)}, data checks {len(compare)}, "
          f"journal rows {len(journal)}, AI news labels {len(labels)}")
    print(f"Raw data copied to {dest}: {', '.join(copied) or 'nothing yet'}")


if __name__ == "__main__":
    main()
