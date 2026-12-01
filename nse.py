#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nse.py - intraday research tools for NSE cash equities.

Analysis and paper trading only. Nothing here can place an order.

An NSE re-implementation of the method in Jake Schincariol's Day Trader skill
pack (MIT, github.com/Jakeschincariol/day-trader-skill): scan for setups, time
the entry on closed 5-minute bars, set the stop and target before the entry,
replay the rest of the session 10,000 times from the stock's own bars, size to
a stated max loss, and check the trade against stated limits.

Data
  Prices      Yahoo Finance chart endpoints (SYMBOL.NS). Free, unofficial, may
              be delayed. Yahoo's NSE 5-minute bars after 15:15 IST are usually
              missing, so nothing here relies on them.
  NSE site    index constituents, trading holidays, price bands, corporate
              announcements, board-meeting dates.

All times are IST. Standard library only. Python 3.8+.

  python3 nse.py clock
  python3 nse.py scan                      # daily setups over the universe
  python3 nse.py orb                       # opening-range breakouts so far today
  python3 nse.py entry RELIANCE --write    # waiting / triggered / expired
  python3 nse.py plan --write              # stop, target, flat-by
  python3 nse.py replay --write            # 10,000 replays + the real history
  python3 nse.py config --budget 200000 --max-loss 1000
  python3 nse.py size --write              # shares that fit the max loss
  python3 nse.py risk                      # PASS / BLOCK
  python3 nse.py news RELIANCE             # exchange filings, results dates
"""
import argparse
import csv
import datetime as dt
import gzip
import http.cookiejar
import io
import json
import math
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.3.0"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30), "IST")
OPEN_MIN = 9 * 60 + 15          # 09:15
CLOSE_MIN = 15 * 60 + 30        # 15:30
BAR = 5                         # minutes
SESSION_BARS = 75
LAST_SLOT = 71                  # the 15:10 bar: the last one Yahoo carries reliably
LAST_RELIABLE_MIN = 15 * 60 + 15
MIN_SESSIONS = 20
FRESH_MINUTES = 15
PAUSE = 0.4
BACKOFF = 5.0
SPARK_MAX = 20
HERE = os.path.dirname(os.path.abspath(__file__))
UA = "Mozilla/5.0 (compatible; nse-day-trader/%s)" % VERSION
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/126.0 Safari/537.36")
INDEX_FILES = {"nifty50": "ind_nifty50list.csv", "nifty100": "ind_nifty100list.csv",
               "nifty200": "ind_nifty200list.csv", "nifty500": "ind_nifty500list.csv"}
INDEX_BASES = ("https://nsearchives.nseindia.com/content/indices/",
               "https://www.niftyindices.com/IndexConstituent/")
BANDS_URL = "https://nsearchives.nseindia.com/content/equities/sec_list.csv"
NSE_API = "https://www.nseindia.com/api/"
DATA_NOTE = "Prices: Yahoo Finance, free and unofficial, may be delayed. Not a live feed."
COST_NOTE = ("Excludes brokerage, STT, exchange and SEBI charges, GST, stamp duty and "
             "slippage. A stop can fill worse than its price.")
DEFAULTS = {
    "or_minutes": 15, "no_entries_before": "09:30", "no_entries_after": "14:30",
    "flat_by": "15:10", "tick": 0.05,
    "budget": None, "max_loss_per_trade": None, "max_daily_loss": None,
    "max_trades_per_day": None, "min_reward_risk": None,
    "cash_buffer_pct": 0, "max_position_pct": 100, "leverage": 1, "blocked": [], "paper": True,
}
SETUP_NAMES = {"breakout_20d": "20-day closing-high breakout", "bull_flag": "bull flag",
               "reclaim_ma20": "reclaimed the 20-day average", "oversold": "oversold (RSI 14 under 30)",
               "oversold_bounce": "oversold bounce"}


class Stop(Exception):
    """A plain one-line refusal or data problem."""


class Ctx:
    offline = None
    sdir = "trader-nse"
    now_arg = None
    bars_file = None      # today's 5-minute bars exported from a TradingView chart
    bars_delay = None     # that feed's delay in seconds, when known


# ------------------------------------------------------------------ small helpers

def inr(x, dec=2):
    neg = x < 0
    whole, _, frac = ("%.*f" % (dec, abs(x))).partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return ("-" if neg else "") + "₹" + whole + (("." + frac) if dec else "")


def hhmm_to_min(s):
    try:
        h, m = str(s).split(":")
        h, m = int(h), int(m)
    except ValueError:
        raise Stop("Not a time: %r. Use HH:MM, IST." % (s,))
    if not (0 <= h < 24 and 0 <= m < 60):
        raise Stop("Not a time: %r. Use HH:MM, IST." % (s,))
    return h * 60 + m


def min_to_hhmm(m):
    return "%02d:%02d" % divmod(int(m), 60)


def real_now():
    return dt.datetime.now(IST)


def now_ist():
    if Ctx.now_arg:
        try:
            return dt.datetime.strptime(Ctx.now_arg, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        except ValueError:
            raise Stop('--now wants "YYYY-MM-DD HH:MM" in IST.')
    return real_now()


def now_min(now):
    return now.hour * 60 + now.minute


def norm(sym):
    s = sym.strip().upper()
    if s.startswith("NSE:"):
        s = s[4:]
    if s.endswith(".NS"):
        s = s[:-3]
    if not s:
        raise Stop("Empty symbol.")
    return s


def spath(*parts):
    return os.path.join(Ctx.sdir, *parts)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except ValueError:
        raise Stop("%s is not valid JSON." % path)


def write_json(path, obj):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def load_config():
    cfg = dict(DEFAULTS)
    cfg.update(read_json(spath("config.json"), {}) or {})
    return cfg


def floor_tick(x, tick):
    return round(math.floor(x / tick + 1e-9) * tick, 2)


def round_tick(x, tick):
    return round(math.floor(x / tick + 0.5 + 1e-9) * tick, 2)


# ------------------------------------------------------------------ network

_opener = None


def _open(url, ua, accept):
    global _opener
    if _opener is None:
        _opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": accept,
                                               "Accept-Language": "en-IN,en;q=0.9"})
    with _opener.open(req, timeout=30) as r:
        data = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        return data


def yahoo(path):
    if Ctx.offline:
        raise Stop("Offline: no saved file for that request.")
    last = "no answer"
    for host in ("query2", "query1"):
        url = "https://%s.finance.yahoo.com%s" % (host, path)
        for attempt in (0, 1):
            try:
                return json.loads(_open(url, UA, "application/json"))
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                if e.code == 404:
                    raise Stop("Yahoo has no data for that symbol. Check the NSE symbol.")
                if e.code == 429 and attempt == 0:
                    time.sleep(BACKOFF)
                    continue
                break
            except (urllib.error.URLError, OSError, ValueError) as e:
                last = str(getattr(e, "reason", e))[:80]
                break
    raise Stop("Yahoo Finance did not answer (%s). No price data, so no result." % last)


def nse_get(url, accept="application/json"):
    """NSE's site wants a browser User-Agent and, sometimes, its cookies first."""
    if Ctx.offline:
        raise Stop("Offline: NSE site not available.")
    try:
        return _open(url, BROWSER_UA, accept)
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            raise Stop("NSE did not answer (HTTP %d)." % e.code)
    except (urllib.error.URLError, OSError) as e:
        raise Stop("NSE did not answer (%s)." % str(getattr(e, "reason", e))[:80])
    try:
        _open("https://www.nseindia.com/", BROWSER_UA, "text/html")
        return _open(url, BROWSER_UA, accept)
    except (urllib.error.URLError, OSError) as e:
        raise Stop("NSE refused the request (%s)." % str(getattr(e, "code", e))[:80])


def _offline_file(name):
    for ext in (".json", ".json.gz"):
        p = os.path.join(Ctx.offline, name + ext)
        if os.path.exists(p):
            with (gzip.open(p, "rt", encoding="utf-8") if ext.endswith(".gz")
                  else open(p, encoding="utf-8")) as fh:
                return json.load(fh)
    return None


def chart(sym, rng, interval="5m"):
    """Return (meta, bars). A bar is {t, o, h, l, c, v}; missing values stay None."""
    raw = None
    if Ctx.offline:
        raw = _offline_file("%s-%s-%s" % (sym, rng, interval))
        if raw is None:
            raise Stop("Offline: no saved chart %s-%s-%s." % (sym, rng, interval))
    else:
        raw = yahoo("/v8/finance/chart/%s?range=%s&interval=%s"
                    % (urllib.parse.quote(sym + ".NS"), rng, interval))
    try:
        res = raw["chart"]["result"][0]
        meta = res["meta"]
        ts = res.get("timestamp") or []
        q = res["indicators"]["quote"][0] if ts else {}
    except (KeyError, IndexError, TypeError):
        raise Stop("Yahoo returned no chart for %s." % sym)
    bars = [{"t": t, "o": q["open"][i], "h": q["high"][i], "l": q["low"][i],
             "c": q["close"][i], "v": q["volume"][i]} for i, t in enumerate(ts)]
    return meta, bars


def spark(symbols, rng, interval, progress=None):
    """Closes for many symbols, 20 a request. Returns ({sym: {...}}, failed_count)."""
    out, failed = {}, 0
    batches = [symbols[i:i + SPARK_MAX] for i in range(0, len(symbols), SPARK_MAX)]
    for k, batch in enumerate(batches):
        if Ctx.offline:
            raw = _offline_file("spark-%s-%s" % (rng, interval)) or {}
        else:
            q = ",".join(urllib.parse.quote(s + ".NS") for s in batch)
            try:
                raw = yahoo("/v7/finance/spark?symbols=%s&range=%s&interval=%s" % (q, rng, interval))
            except Stop:
                raw = {}
            if k + 1 < len(batches):
                time.sleep(PAUSE)
        got = {}
        for item in ((raw.get("spark") or {}).get("result") or []):
            try:
                r = item["response"][0]
                closes = r["indicators"]["quote"][0]["close"]
                pts = [(t, c) for t, c in zip(r.get("timestamp") or [], closes) if c is not None]
                m = r["meta"]
                got[norm(item["symbol"])] = {"pts": pts, "price": m.get("regularMarketPrice"),
                                             "volume": m.get("regularMarketVolume") or 0,
                                             "prev": m.get("chartPreviousClose")}
            except (KeyError, IndexError, TypeError):
                continue
        for s in batch:
            if s in got and got[s]["pts"]:
                out[s] = got[s]
            else:
                failed += 1
        if progress and len(batches) > 3:
            progress("  %d of %d requests" % (k + 1, len(batches)))
    return out, failed


# ------------------------------------------------------------------ calendar

_hol = {}


def fetch_nse_holidays():
    raw = json.loads(nse_get(NSE_API + "holiday-master?type=trading"))
    years = {}
    for x in raw.get("CM") or []:
        try:
            d = dt.datetime.strptime(x["tradingDate"], "%d-%b-%Y").date()
        except (KeyError, ValueError):
            continue
        years.setdefault(str(d.year), {})[d.isoformat()] = str(x.get("description", "")).rstrip("*").strip()
    if not years:
        raise Stop("NSE's holiday list came back empty.")
    return years


def holidays_for(year):
    """{date: name} for the year, or None when no list is known."""
    y = str(year)
    if y in _hol:
        return _hol[y]
    cache = read_json(spath("state", "holidays.json"), {}) or {}
    got = cache.get(y)
    if got is None:
        bundled = read_json(os.path.join(HERE, "holidays.json"), {}) or {}
        got = (bundled.get("years") or {}).get(y)
    if got is None and not Ctx.offline:
        try:
            fetched = fetch_nse_holidays()
            cache.update(fetched)
            write_json(spath("state", "holidays.json"), cache)
            got = cache.get(y)
        except Stop:
            got = None
    _hol[y] = got
    return got


def day_status(d):
    """(is_trading_day, reason_if_closed, calendar_known)."""
    if d.weekday() >= 5:
        return False, "weekend", True
    h = holidays_for(d.year)
    if h is None:
        return True, "", False
    if d.isoformat() in h:
        return False, "NSE holiday: %s" % h[d.isoformat()], True
    return True, "", True


def next_open(now):
    d = now.date()
    if day_status(d)[0] and now_min(now) < OPEN_MIN:
        return d
    for _ in range(15):
        d += dt.timedelta(days=1)
        if day_status(d)[0]:
            return d
    return None


def phase(now, cfg):
    """closed | pre-open | forming | open | after."""
    ok, why, _ = day_status(now.date())
    if not ok:
        return "closed", why
    m = now_min(now)
    if m < OPEN_MIN:
        return "pre-open", "opens 09:15 IST"
    if m >= CLOSE_MIN:
        return "after", "closed at 15:30 IST"
    if m < OPEN_MIN + cfg["or_minutes"]:
        return "forming", "the opening range is still forming"
    return "open", ""


def calendar_warning(d):
    if not day_status(d)[2]:
        return ("NSE's %d holiday list is not loaded: a weekday is assumed open. "
                "Check nseindia.com, then run: nse.py holidays --refresh" % d.year)
    return None


# ------------------------------------------------------------------ bars

def sessions(bars):
    """{date: {slot: bar}} for complete, on-grid, regular-session 5-minute bars."""
    out = {}
    for b in bars:
        if None in (b["o"], b["h"], b["l"], b["c"]):
            continue
        t = dt.datetime.fromtimestamp(b["t"], IST)
        m = t.hour * 60 + t.minute
        if t.second or (m - OPEN_MIN) % BAR or not (OPEN_MIN <= m < CLOSE_MIN):
            continue
        out.setdefault(t.date(), {})[(m - OPEN_MIN) // BAR] = b
    return out


def completed_bars(date, now):
    """How many 5-minute bars of that session have closed by now."""
    if now.date() > date:
        return SESSION_BARS
    if now.date() < date:
        return 0
    return max(0, min(SESSION_BARS, (now_min(now) - OPEN_MIN) // BAR))


def slot_close(slot):
    return OPEN_MIN + (slot + 1) * BAR


def is_live(date):
    return date == real_now().date() and not Ctx.offline


def read_bars_file(sym):
    """Bars exported from a TradingView chart: {"symbol":..., "rows": [[t,o,h,l,c,v],...]} or a bare list."""
    try:
        with open(Ctx.bars_file, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        raise Stop("No bars file at %s." % Ctx.bars_file)
    except ValueError:
        raise Stop("%s is not valid JSON." % Ctx.bars_file)
    rows = raw.get("rows") if isinstance(raw, dict) else raw
    if isinstance(raw, dict) and raw.get("symbol"):
        got = str(raw["symbol"]).split(":")[-1].upper()
        if got != sym:
            raise Stop("Refused: the bars file is for %s, not %s." % (got, sym))
    if isinstance(raw, dict) and raw.get("resolution") not in (None, "5", 5):
        raise Stop("Refused: the bars file is on the %s timeframe; this needs 5-minute bars." % raw["resolution"])
    bars = []
    try:
        for r in rows:
            t, o, h, l, c = r[0], r[1], r[2], r[3], r[4]
            bars.append({"t": int(t), "o": float(o), "h": float(h), "l": float(l), "c": float(c),
                         "v": int(r[5]) if len(r) > 5 and r[5] is not None else 0})
    except (TypeError, ValueError, IndexError):
        raise Stop("The bars file needs rows of [time, open, high, low, close, volume].")
    if not bars:
        raise Stop("The bars file is empty.")
    return bars


def data_note():
    if Ctx.bars_file:
        d = Ctx.bars_delay
        return ("Prices: bars read from your TradingView chart%s. Not a live feed."
                % ("" if d is None else (", real-time feed" if d == 0 else ", a feed delayed %d minutes" % round(d / 60))))
    return DATA_NOTE


def load_day(sym, now):
    """({slot: bar} for now's date, previous close, all sessions)."""
    date = now.date()
    if Ctx.bars_file:
        ses = sessions(read_bars_file(sym))
        earlier = sorted(d for d in ses if d < date)
        prev = ses[earlier[-1]][max(ses[earlier[-1]])]["c"] if earlier else None
        return ses.get(date, {}), prev, ses
    rng = "1d" if is_live(date) else "60d"
    meta, bars = chart(sym, rng)
    ses = sessions(bars)
    prev = None
    if rng == "1d":
        prev = meta.get("chartPreviousClose")
    else:
        earlier = sorted(d for d in ses if d < date)
        if earlier:
            e = ses[earlier[-1]]
            prev = e[max(e)]["c"]
    return ses.get(date, {}), prev, ses


def quote(sym):
    """Latest price from Yahoo's chart meta."""
    meta, _ = chart(sym, "1d")
    px, t = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if px is None or t is None:
        raise Stop("No quote for %s." % sym)
    return {"symbol": sym, "price": float(px), "time": dt.datetime.fromtimestamp(t, IST),
            "prev": meta.get("chartPreviousClose")}


def bands():
    """{symbol: band} from NSE's security list (EQ/BE series). Cached for the day."""
    path = spath("state", "bands.json")
    cache = read_json(path, {}) or {}
    today = real_now().date().isoformat()
    if cache.get("read") == today or Ctx.offline:
        return cache.get("bands", {})
    try:
        text = nse_get(BANDS_URL, "text/csv").decode("utf-8", "replace")
    except Stop:
        return cache.get("bands", {})
    out = {}
    for row in csv.DictReader(io.StringIO(text)):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if row.get("Series") in ("EQ", "BE") and row.get("Symbol"):
            out[row["Symbol"]] = row.get("Band", "")
    if out:
        write_json(path, {"read": today, "source": BANDS_URL, "bands": out})
    return out


def band_text(sym, prev=None, bd=None):
    b = (bd if bd is not None else bands()).get(sym)
    if not b:
        return None
    if b.lower().startswith("no"):
        return "Price band: none listed (no fixed daily limit in NSE's security list)."
    try:
        pct = float(b)
    except ValueError:
        return None
    if prev:
        return ("Price band %g%%: today's limits about %s to %s (from the previous close %s)."
                % (pct, inr(prev * (1 - pct / 100)), inr(prev * (1 + pct / 100)), inr(prev)))
    return "Price band %g%%." % pct


# ------------------------------------------------------------------ indicators

def rsi14(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        ch = closes[i] - closes[i - 1]
        gains += max(ch, 0)
        losses += max(-ch, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        ch = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(ch, 0)) / n
        al = (al * (n - 1) + max(-ch, 0)) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def daily_setups(c):
    """Rule matches on daily closes (oldest first). Needs 30 closes."""
    hits = []
    if len(c) < 30:
        return hits
    if c[-1] > max(c[-21:-1]):
        hits.append("breakout_20d")
    if c[-6] / c[-16] - 1 > 0.10 and max(c[-5:]) / min(c[-5:]) - 1 <= 0.05:
        hits.append("bull_flag")
    if c[-2] < sum(c[-21:-1]) / 20 and c[-1] > sum(c[-20:]) / 20:
        hits.append("reclaim_ma20")
    r_now, r_prev = rsi14(c), rsi14(c[:-1])
    if r_now is not None and r_now < 30:
        hits.append("oversold")
    if r_prev is not None and r_prev < 30 and c[-1] > c[-2]:
        hits.append("oversold_bounce")
    return hits


# ------------------------------------------------------------------ entry / exit logic

def evaluate_entry(day, n_done, cfg, setup="orb", level=None, min_vol_x=None):
    """Pure rule: the first completed bar after the range that CLOSES above the level."""
    or_bars = max(1, int(cfg["or_minutes"]) // BAR)
    res = {"setup": setup, "or_bars": or_bars, "status": "waiting"}
    if n_done < or_bars:
        res["status"] = "forming"
        return res
    rng = [day.get(i) for i in range(or_bars)]
    if any(b is None for b in rng):
        res.update(status="no-data", reason="a bar of the opening range is missing from the data")
        return res
    res["or_high"] = max(b["h"] for b in rng)
    res["or_low"] = min(b["l"] for b in rng)
    lvl = res["or_high"] if setup == "orb" else level
    if lvl is None:
        raise Stop("A level setup needs --level PRICE.")
    res["level"] = lvl
    vols = [b["v"] for b in rng if b["v"]]
    avg_vol = sum(vols) / len(vols) if vols else None
    after = hhmm_to_min(cfg["no_entries_after"])
    before = hhmm_to_min(cfg["no_entries_before"])
    last = None
    for i in range(or_bars, n_done):
        b = day.get(i)
        if b is None:
            continue
        last = (i, b)
        if b["c"] > lvl + 1e-9 and slot_close(i) >= before:
            if min_vol_x:
                if avg_vol is None or (b["v"] or 0) < min_vol_x * avg_vol:
                    continue
                res["volume_x"] = round((b["v"] or 0) / avg_vol, 2)
            if slot_close(i) > after:
                res.update(status="expired",
                           reason="the first close above the level came at %s, after the %s entry cutoff"
                           % (min_to_hhmm(slot_close(i)), cfg["no_entries_after"]))
                return res
            res.update(status="triggered", entry_slot=i, entry_price=round(b["c"], 2),
                       entry_time=min_to_hhmm(slot_close(i)))
            return res
    if last:
        res["last_slot"], res["last_close"] = last[0], round(last[1]["c"], 2)
    if OPEN_MIN + n_done * BAR > after:
        res.update(status="expired", reason="no close above the level by the %s entry cutoff"
                   % cfg["no_entries_after"])
    return res


def atr_at(day, entry_slot, n=14):
    trs, pc = [], None
    for i in range(entry_slot + 1):
        b = day.get(i)
        if b is None:
            continue
        tr = b["h"] - b["l"] if pc is None else max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc))
        trs.append(tr)
        pc = b["c"]
    use = trs[-n:]
    if not use:
        raise Stop("No bars to compute an ATR from.")
    return sum(use) / len(use), len(use)


def stop_price(rule, entry, or_high, or_low, atr=None):
    """(raw stop, plain description) for a long."""
    r = rule.lower()
    if r in ("or-mid", "or-low"):
        if or_high is None or or_low is None:
            raise Stop("That stop needs an opening range. Name one: --stop price:X or pct:X.")
        if r == "or-mid":
            return (or_high + or_low) / 2, "opening-range midpoint"
        return or_low, "opening-range low"
    kind, _, val = r.partition(":")
    try:
        x = float(val)
    except ValueError:
        raise Stop("Stop rule %r not understood. Use or-mid, or-low, price:X, pct:X or atr:K." % rule)
    if kind == "price":
        return x, "your price"
    if kind == "pct":
        return entry * (1 - x / 100), "%g%% under the entry" % x
    if kind == "atr":
        if atr is None:
            raise Stop("An ATR stop needs the session's bars.")
        return entry - x * atr, "%g x ATR under the entry" % x
    raise Stop("Stop rule %r not understood. Use or-mid, or-low, price:X, pct:X or atr:K." % rule)


def make_plan(entry, stop_raw, target_rule, tick):
    """Round, compute risk and target, refuse what makes no sense. Long side only."""
    stop = floor_tick(stop_raw, tick)
    if stop >= entry:
        raise Stop("Refused: the stop (%s) is at or above the entry (%s). Long side only."
                   % (inr(stop), inr(entry)))
    risk = round(entry - stop, 2)
    if risk < entry * 0.0005:
        raise Stop("Refused: a stop %s from the entry is under 0.05%% of the price, too tight "
                   "to survive the spread." % inr(risk))
    t = target_rule.strip()
    if t.lower().startswith("price:"):
        try:
            target = round_tick(float(t[6:]), tick)
        except ValueError:
            raise Stop("Target %r not understood. Use 2R, 1.5R or price:X." % target_rule)
        desc = "your price"
    elif t.upper().endswith("R"):
        try:
            mult = float(t[:-1])
        except ValueError:
            raise Stop("Target %r not understood. Use 2R, 1.5R or price:X." % target_rule)
        target = round_tick(entry + mult * risk, tick)
        desc = "%gR (%g times the risk)" % (mult, mult)
    else:
        raise Stop("Target %r not understood. Use 2R, 1.5R or price:X." % target_rule)
    if target <= entry:
        raise Stop("Refused: the target (%s) is at or below the entry (%s)." % (inr(target), inr(entry)))
    return {"stop": stop, "risk_per_share": risk, "target": target, "target_desc": desc,
            "target_r": round((target - entry) / risk, 3)}


# ------------------------------------------------------------------ replay (time machine)

def full_sessions(ses, before_date):
    """Past sessions with every bar from 09:15 to the 15:10 bar present."""
    out = []
    for d in sorted(ses):
        if d < before_date and all(i in ses[d] for i in range(LAST_SLOT + 1)):
            out.append((d, ses[d]))
    return out


def build_pool(full):
    pool = {j: [] for j in range(1, LAST_SLOT + 1)}
    for _, day in full:
        for j in range(1, LAST_SLOT + 1):
            pc, b = day[j - 1]["c"], day[j]
            pool[j].append((b["o"] / pc, b["h"] / pc, b["l"] / pc, b["c"] / pc))
    return pool


def end_slot_for(until_min):
    if until_min > LAST_RELIABLE_MIN:
        raise Stop("Replays end at 15:15 IST at the latest: Yahoo's NSE 5-minute bars after "
                   "that are usually missing.")
    return (until_min - OPEN_MIN) // BAR - 1


def simulate(entry, stop, target, entry_slot, end_slot, pool, replays=10000, seed=19, window=2):
    if entry_slot >= end_slot:
        raise Stop("Refused: the entry bar is at or after the end of the replay window.")
    rnd = random.Random(seed)
    cands = []
    for j in range(entry_slot + 1, end_slot + 1):
        c = []
        for k in range(max(1, j - window), min(LAST_SLOT, j + window) + 1):
            c.extend(pool[k])
        if not c:
            raise Stop("No past bars to draw from.")
        cands.append(c)
    risk = entry - stop
    n_t = n_s = n_n = green = 0
    r_sum = 0.0
    finals = []
    for _ in range(replays):
        p, hit = entry, None
        for c in cands:
            ro, rh, rl, rc = c[int(rnd.random() * len(c))]
            if hit is None:
                if p * rl <= stop or p * ro <= stop:
                    hit = "stop"
                elif p * rh >= target:
                    hit = "target"
            p *= rc
        finals.append(p)
        if hit == "target":
            n_t += 1
            green += 1
            r_sum += (target - entry) / risk
        elif hit == "stop":
            n_s += 1
            r_sum -= 1.0
        else:
            n_n += 1
            green += p > entry
            r_sum += (p - entry) / risk
    finals.sort()

    def pct(q):
        return finals[min(len(finals) - 1, int(q * (len(finals) - 1)))]
    return {"replays": replays, "seed": seed, "window": window, "bars": len(cands),
            "target_first": n_t / replays, "stop_first": n_s / replays, "neither": n_n / replays,
            "green": green / replays, "avg_r": r_sum / replays,
            "close_median": pct(0.5), "close_p05": pct(0.05), "close_p95": pct(0.95)}


def history(full, plan, cfg, end_slot):
    """The same opening-range rule on each past session: what really happened."""
    if plan.get("setup") != "orb":
        return None
    rule = plan.get("stop_rule", "or-mid")
    risk_frac = plan["risk_per_share"] / plan["entry"]
    out = {"sessions": len(full), "fired": 0, "target": 0, "stop": 0, "neither": 0, "r": []}
    for _, day in full:
        ev = evaluate_entry(day, end_slot + 1, cfg, "orb")
        if ev["status"] != "triggered" or ev["entry_slot"] >= end_slot:
            continue
        e = ev["entry_price"]
        if rule == "or-mid":
            raw = (ev["or_high"] + ev["or_low"]) / 2
        elif rule == "or-low":
            raw = ev["or_low"]
        else:
            raw = e * (1 - risk_frac)
        s = floor_tick(raw, cfg["tick"])
        risk = e - s
        if risk <= 0:
            continue
        t = e + plan["target_r"] * risk
        out["fired"] += 1
        res = None
        for j in range(ev["entry_slot"] + 1, end_slot + 1):
            b = day[j]
            if b["l"] <= s or b["o"] <= s:
                res = "stop"
                break
            if b["h"] >= t:
                res = "target"
                break
        if res == "target":
            out["target"] += 1
            out["r"].append(plan["target_r"])
        elif res == "stop":
            out["stop"] += 1
            out["r"].append(-1.0)
        else:
            out["neither"] += 1
            out["r"].append((day[end_slot]["c"] - e) / risk)
    out["avg_r"] = sum(out["r"]) / len(out["r"]) if out["r"] else None
    del out["r"]
    return out


def verdict(mc, target_r):
    """One line from the numbers: target-first share of decided replays vs break-even."""
    decided = mc["target_first"] + mc["stop_first"]
    lines = []
    if decided <= 0:
        return ["No replay reached the stop or the target."]
    share = mc["target_first"] / decided
    need = 1 / (1 + target_r)
    diff = share - need
    nums = "target first %.1f %% vs stop first %.1f %%" % (mc["target_first"] * 100, mc["stop_first"] * 100)
    if abs(diff) < 0.05:
        head = "Close to a coin flip" if abs(target_r - 1) < 1e-6 else "Close to break-even"
    elif abs(diff) < 0.15:
        head = "Leans toward the target" if diff > 0 else "Leans toward the stop"
    else:
        head = "Strongly toward the target" if diff > 0 else "Strongly toward the stop"
    lines.append("%s: %s (the target must come first in %.0f %% of decided replays to break even; it did in %.1f %%)."
                 % (head, nums, need * 100, share * 100))
    if mc["neither"] > 0.40:
        lines.append("%.1f %% of the replays hit neither; the price at the end decides those." % (mc["neither"] * 100))
    if (diff > 0.05 and mc["avg_r"] < 0) or (diff < -0.05 and mc["avg_r"] > 0):
        lines.append("Average R is %+.3f, against that lean." % mc["avg_r"])
    return lines


# ------------------------------------------------------------------ sizing / risk logic

def buying_power(cfg):
    """(budget x leverage, leverage). Leverage is the user's own setting; 1 means cash."""
    lev = float(cfg.get("leverage") or 1)
    if lev < 1:
        raise Stop("Leverage must be 1 or more (1 = cash).")
    return cfg["budget"] * lev, lev


def size_position(cfg, entry, stop):
    """Whole shares inside the stated limits. Returns (qty, limits, deciding limit)."""
    if not cfg.get("budget") or not cfg.get("max_loss_per_trade"):
        raise Stop("Sizing needs your numbers first: nse.py config --budget AMOUNT --max-loss AMOUNT. "
                   "Nothing is assumed for you.")
    risk = entry - stop
    power, lev = buying_power(cfg)
    lev_txt = "" if lev == 1 else " x %g leverage" % lev
    limits = [
        ("max loss", int(cfg["max_loss_per_trade"] / risk + 1e-9),
         "%s / %s risk a share" % (inr(cfg["max_loss_per_trade"]), inr(risk))),
        ("position cap", int(power * cfg["max_position_pct"] / 100 / entry + 1e-9),
         "%g%% of %s%s / %s" % (cfg["max_position_pct"], inr(cfg["budget"], 0), lev_txt, inr(entry))),
        ("cash" if lev == 1 else "buying power", int(power * (1 - cfg["cash_buffer_pct"] / 100) / entry + 1e-9),
         "%s%s after a %g%% buffer / %s" % (inr(cfg["budget"], 0), lev_txt, cfg["cash_buffer_pct"], inr(entry))),
    ]
    qty = min(x[1] for x in limits)
    decider = next(x[0] for x in limits if x[1] == qty)
    return qty, limits, decider


def check_order(o, cfg, now, journal_today, fresh_price=None):
    """(blocks, warnings, facts) for one proposed long entry."""
    blocks, warns = [], []
    sym, qty = o.get("symbol"), o.get("qty")
    p = o.get("plan") or {}
    entry, stop, target = p.get("entry"), o.get("stop"), o.get("target")
    if not sym or not isinstance(qty, int) or qty <= 0 or o.get("side") != "buy":
        return ["format: needs a symbol, side buy and a whole number of shares"], warns, {}
    if stop is None:
        return ["stop: no stop on the order"], warns, {}
    if entry is None:
        return ["format: the order has no planned entry"], warns, {}
    ref, ref_from = entry, "the plan's entry"
    if fresh_price and fresh_price > entry:
        ref, ref_from = fresh_price, "the latest price"
    if stop >= ref:
        blocks.append("stop: the stop %s is not below the entry %s" % (inr(stop), inr(ref)))
        return blocks, warns, {}
    risk = ref - stop
    loss = qty * risk
    facts = {"entry": ref, "entry_from": ref_from, "risk": risk, "max_loss": loss,
             "reward_risk": (target - ref) / risk if target else None}
    if sym in [norm(b) for b in cfg.get("blocked") or []]:
        blocks.append("blocked: %s is on your blocked list" % sym)
    if not cfg.get("max_loss_per_trade"):
        blocks.append("loss: no max loss per trade is set (nse.py config --max-loss AMOUNT)")
    elif loss > cfg["max_loss_per_trade"] + 1e-6:
        blocks.append("loss: %d shares x %s = %s at the stop, over your %s max loss per trade"
                      % (qty, inr(risk), inr(loss), inr(cfg["max_loss_per_trade"])))
    if cfg.get("min_reward_risk") is not None and target:
        if facts["reward_risk"] + 1e-9 < cfg["min_reward_risk"]:
            blocks.append("reward:risk %.2f is under your minimum %g" % (facts["reward_risk"], cfg["min_reward_risk"]))
    if cfg.get("budget"):
        power, lev = buying_power(cfg)
        value = qty * ref
        facts["position_value"], facts["capital_multiple"], facts["leverage"] = value, value / cfg["budget"], lev
        facts["loss_pct_capital"] = loss / cfg["budget"] * 100
        what = ("%s budget" % inr(cfg["budget"], 0) if lev == 1
                else "%s buying power (%s x %g)" % (inr(power, 0), inr(cfg["budget"], 0), lev))
        if value > power * cfg["max_position_pct"] / 100 + 1e-6:
            blocks.append("position: %s is over %g%% of your %s" % (inr(value), cfg["max_position_pct"], what))
        if value > power * (1 - cfg["cash_buffer_pct"] / 100) + 1e-6:
            if lev == 1:
                blocks.append("cash: %s needs more than your budget after the %g%% buffer (no margin is assumed)"
                              % (inr(value), cfg["cash_buffer_pct"]))
            else:
                blocks.append("buying power: %s needs more than your %s after the %g%% buffer"
                              % (inr(value), what, cfg["cash_buffer_pct"]))
    else:
        warns.append("no budget set, so position and cash limits were not checked")
    used = sum(j.get("max_loss", 0) for j in journal_today)
    facts["day_trades"], facts["day_loss"] = len(journal_today), used
    if cfg.get("max_daily_loss") is not None:
        if used + loss > cfg["max_daily_loss"] + 1e-6:
            blocks.append("daily loss: %s already at risk today plus %s is over your %s daily limit"
                          % (inr(used), inr(loss), inr(cfg["max_daily_loss"])))
    else:
        warns.append("no daily loss limit set")
    if cfg.get("max_trades_per_day") is not None and len(journal_today) >= cfg["max_trades_per_day"]:
        blocks.append("trades: %d of %d trades already logged today"
                      % (len(journal_today), cfg["max_trades_per_day"]))
    if any(j.get("symbol") == sym for j in journal_today):
        blocks.append("duplicate: %s is already in today's journal" % sym)
    ph, why = phase(now, cfg)
    m = now_min(now)
    if ph in ("closed", "pre-open", "after"):
        blocks.append("window: the market is not open (%s)" % why)
    elif m < hhmm_to_min(cfg["no_entries_before"]) or m > hhmm_to_min(cfg["no_entries_after"]):
        blocks.append("window: %s is outside your entry window %s to %s"
                      % (min_to_hhmm(m), cfg["no_entries_before"], cfg["no_entries_after"]))
    if p.get("date") and p["date"] != now.date().isoformat():
        blocks.append("stale: the plan is for %s, not today" % p["date"])
    return blocks, warns, facts


# ------------------------------------------------------------------ commands

def out(*lines):
    for ln in lines:
        print(ln)


def head_line(now):
    return now.strftime("%a %Y-%m-%d %H:%M IST")


def cmd_clock(a):
    now, cfg = now_ist(), load_config()
    ph, why = phase(now, cfg)
    label = {"closed": "NSE CLOSED", "pre-open": "NSE NOT OPEN YET", "after": "NSE CLOSED",
             "forming": "NSE OPEN", "open": "NSE OPEN"}[ph]
    out("%s  (%s)%s" % (label, head_line(now), (": " + why) if why else ""))
    out("Regular session 09:15 to 15:30 IST. Entry window %s to %s, flat by %s (your config)."
        % (cfg["no_entries_before"], cfg["no_entries_after"], cfg["flat_by"]))
    if ph in ("closed", "after", "pre-open"):
        nxt = next_open(now)
        if nxt:
            out("Next session: %s 09:15 IST." % nxt.strftime("%a %Y-%m-%d"))
    w = calendar_warning(now.date())
    if w:
        out("NOTE " + w)
    out("Special sessions (Budget day, Muhurat trading) are not modelled.")
    return 0


def cmd_holidays(a):
    year = now_ist().year
    if a.refresh:
        fetched = fetch_nse_holidays()
        cache = read_json(spath("state", "holidays.json"), {}) or {}
        cache.update(fetched)
        write_json(spath("state", "holidays.json"), cache)
        _hol.clear()
        out("Refreshed from NSE: %s." % ", ".join("%s (%d dates)" % (y, len(v)) for y, v in sorted(fetched.items())))
    for y in (year, year + 1):
        h = holidays_for(y)
        if h is None:
            out("%d: no list loaded. NSE publishes it by circular, usually in December." % y)
            continue
        out("%d NSE capital-market holidays:" % y)
        for d, name in sorted(h.items()):
            dd = dt.date.fromisoformat(d)
            out("  %s %s  %s%s" % (d, dd.strftime("%a"), name, "  (weekend)" if dd.weekday() >= 5 else ""))
    return 0


def fetch_universe(index):
    fname = INDEX_FILES[index]
    text, src = None, None
    for base in INDEX_BASES:
        try:
            text = nse_get(base + fname, "text/csv").decode("utf-8-sig", "replace")
            src = base + fname
            if "Symbol" in text[:200]:
                break
            text = None
        except Stop:
            continue
    if not text:
        raise Stop("Could not download the %s list from NSE or niftyindices.com." % index)
    rows = []
    for row in csv.DictReader(io.StringIO(text)):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if row.get("Series", "EQ") == "EQ" and row.get("Symbol"):
            rows.append((row["Symbol"], row.get("Company Name", ""), row.get("Industry", "")))
    if not rows:
        raise Stop("The %s list came back empty." % index)
    return rows, src


def cmd_universe(a):
    rows, src = fetch_universe(a.index)
    path = spath("universe.txt")
    os.makedirs(Ctx.sdir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# index=%s read=%s source=%s\n" % (a.index, real_now().strftime("%Y-%m-%d %H:%M IST"), src))
        for s, name, ind in rows:
            fh.write("%s|%s|%s\n" % (s, name, ind))
    out("%d %s constituents (series EQ) written to %s." % (len(rows), a.index, path), "Source: %s" % src)
    return 0


def read_universe(a):
    """(symbols, label). --symbols wins; else trader-nse/universe.txt; else fetch Nifty 200."""
    if getattr(a, "symbols", None):
        syms = [norm(s) for s in a.symbols.replace(",", " ").split()]
        return syms, "%d named symbols" % len(syms)
    if getattr(a, "watchlist", False):
        wl = read_json(spath("watchlist.json"))
        if not wl or not wl.get("hits"):
            raise Stop("No watchlist yet. Run: nse.py scan")
        syms = [h["symbol"] for h in wl["hits"]]
        return syms, "%d symbols from the watchlist" % len(syms)
    path = spath("universe.txt")
    if not os.path.exists(path):
        if Ctx.offline:
            raise Stop("Offline: no universe file. Use --symbols.")
        rows, src = fetch_universe("nifty200")
        os.makedirs(Ctx.sdir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# index=nifty200 read=%s source=%s\n" % (real_now().strftime("%Y-%m-%d %H:%M IST"), src))
            for s, name, ind in rows:
                fh.write("%s|%s|%s\n" % (s, name, ind))
    label, syms = "universe", []
    with open(path, encoding="utf-8") as fh:
        for ln in fh:
            if ln.startswith("#"):
                for part in ln[1:].split():
                    if part.startswith("index="):
                        label = part[6:]
                continue
            if ln.strip():
                syms.append(ln.split("|")[0].strip())
    return syms, "%d %s stocks" % (len(syms), label)


def progress(msg):
    print(msg, file=sys.stderr)


def cmd_scan(a):
    now = now_ist()
    syms, label = read_universe(a)
    got, failed = spark(syms, "3mo", "1d", progress)
    today, session_done = now.date(), now_min(now) >= CLOSE_MIN
    bd = bands()
    hits, liquid, scanned, last_dates = [], 0, 0, set()
    for s in syms:
        g = got.get(s)
        if not g:
            continue
        pts = g["pts"]
        while pts and dt.datetime.fromtimestamp(pts[-1][0], IST).date() > today:
            pts = pts[:-1]
        if pts and dt.datetime.fromtimestamp(pts[-1][0], IST).date() == today and not session_done:
            pts = pts[:-1]          # today's daily bar is not finished
        closes = [c for _, c in pts]
        if len(closes) < 30:
            continue
        scanned += 1
        last_dates.add(dt.datetime.fromtimestamp(pts[-1][0], IST).date())
        if closes[-1] < a.min_price or g["volume"] < a.min_volume:
            continue
        liquid += 1
        st = daily_setups(closes)
        if st:
            hits.append({"symbol": s, "setups": st, "close": round(closes[-1], 2), "volume": g["volume"],
                         "value": closes[-1] * g["volume"], "band": bd.get(s)})
    hits.sort(key=lambda h: -h["value"])
    as_of = max(last_dates).isoformat() if last_dates else None
    out("Daily scan, %s. Closes through %s." % (head_line(now), as_of or "?"))
    out("Fetched %d of %d charts (%d failed or had no data); %d with 30+ closes; %d passed the "
        "liquidity floor (price >= %s, volume >= %s)."
        % (len(got), len(syms), failed, scanned, liquid, inr(a.min_price, 0), format(a.min_volume, ",")))
    if failed:
        out("PARTIAL: this is not the whole %s." % label)
    if not hits:
        out("No chart matched a rule.")
    for key in SETUP_NAMES:
        grp = [h for h in hits if key in h["setups"]]
        if grp:
            out("", "%s (%d), most traded first:" % (SETUP_NAMES[key], len(grp)))
            for h in grp[:a.show]:
                out("  %-12s %12s  vol %s%s" % (h["symbol"], inr(h["close"]), format(h["volume"], ","),
                                                ("  band %s%%" % h["band"]) if (h.get("band") or "")[:1].isdigit() else ""))
            if len(grp) > a.show:
                out("  ... and %d more" % (len(grp) - a.show))
    out("", "A scan lists charts that matched a rule on daily closes. It is not a list of stocks to buy.",
        DATA_NOTE)
    if not session_done and day_status(today)[0] and now_min(now) >= OPEN_MIN:
        out("The session is open: volume is the day so far and today's bar is left out.")
    if not a.no_write:
        write_json(spath("watchlist.json"), {"mode": "daily", "as_of": now.isoformat(), "closes_through": as_of,
                                              "universe": label, "scanned": scanned, "failed": failed, "hits": hits})
        out("Wrote %s." % spath("watchlist.json"))
    return 0 if hits else 1


def cmd_orb(a):
    now, cfg = now_ist(), load_config()
    if a.at:
        now = now.replace(hour=hhmm_to_min(a.at) // 60, minute=hhmm_to_min(a.at) % 60)
    ph, why = phase(now, cfg)
    or_bars = cfg["or_minutes"] // BAR
    if ph == "closed" or ph == "pre-open":
        raise Stop("No opening-range scan: %s (%s)." % (why, head_line(now)))
    n_done = completed_bars(now.date(), now)
    if n_done < or_bars + 1:
        raise Stop("Too early: the first bar after the %d-minute range closes at %s IST."
                   % (cfg["or_minutes"], min_to_hhmm(slot_close(or_bars))))
    syms, label = read_universe(a)
    date = now.date()
    got, failed = spark(syms, "1d" if is_live(date) else "5d", "5m", progress)
    cands, usable = [], 0
    for s in syms:
        g = got.get(s)
        if not g:
            continue
        day = {}
        for t, c in g["pts"]:
            x = dt.datetime.fromtimestamp(t, IST)
            m = x.hour * 60 + x.minute
            if x.date() == date and not x.second and (m - OPEN_MIN) % BAR == 0 and OPEN_MIN <= m < CLOSE_MIN:
                day[(m - OPEN_MIN) // BAR] = c
        n = 0
        while n < n_done and n in day:
            n += 1
        if n < or_bars + 1 or n_done - n > 2:
            continue                      # a gap: a halt, a thin stock, or data not in yet
        usable += 1
        top = max(day[i] for i in range(or_bars))
        if any(day[i] >= top for i in range(or_bars, n)):
            cands.append((g["price"] * g["volume"] if g["price"] else 0, s))
    cands.sort(reverse=True)
    check = cands if a.max_confirm == 0 else cands[:a.max_confirm]
    bd = bands()
    hits = []
    for k, (_, s) in enumerate(check):
        try:
            day, prev, _ = load_day(s, now)
        except Stop:
            continue
        ev = evaluate_entry(day, n_done, cfg, "orb")
        if ev["status"] == "triggered":
            hits.append({"symbol": s, "time": ev["entry_time"], "price": ev["entry_price"],
                         "or_high": round(ev["or_high"], 2), "or_low": round(ev["or_low"], 2),
                         "over_pct": round((ev["entry_price"] / ev["or_high"] - 1) * 100, 2),
                         "band": bd.get(s)})
        if not Ctx.offline and k + 1 < len(check):
            time.sleep(PAUSE)
    hits.sort(key=lambda h: h["time"])
    out("Opening-range breakout scan at %s (range = first %d minutes, 5-minute bars)."
        % (head_line(now), cfg["or_minutes"]))
    out("Fetched %d of %d charts (%d failed or had no data); %d usable; %d candidates; %d confirmed "
        "with real highs and lows." % (len(got), len(syms), failed, usable, len(cands), len(check)))
    if len(check) < len(cands):
        out("PARTIAL: only the %d most traded candidates were checked; %d were skipped (--max-confirm 0 checks all)."
            % (len(check), len(cands) - len(check)))
    if failed:
        out("PARTIAL: this is not the whole %s." % label)
    out("%d of those closed above their opening-range high inside the entry window by %s:"
        % (len(hits), min_to_hhmm(now_min(now))))
    for h in hits[:a.show]:
        out("  %s  %-12s %12s  range %s to %s  +%.2f%% over" % (h["time"], h["symbol"], inr(h["price"]),
                                                                 inr(h["or_low"]), inr(h["or_high"]), h["over_pct"]))
    if len(hits) > a.show:
        out("  ... and %d more" % (len(hits) - a.show))
    out("", "A hit is a chart that matched a rule, not a stock to buy. A hit goes stale as the price moves on: "
        "re-check with `nse.py entry SYMBOL` before acting.", DATA_NOTE)
    if not a.no_write:
        write_json(spath("watchlist.json"), {"mode": "orb", "as_of": now.isoformat(), "universe": label,
                                              "usable": usable, "failed": failed, "hits": hits})
        out("Wrote %s." % spath("watchlist.json"))
    return 0 if hits else 1


def entry_report(sym, now, cfg, a):
    ph, why = phase(now, cfg)
    lines = ["%s  %s  %s on 5-minute bars" % (sym, head_line(now),
             "opening-range breakout (%d-minute range)" % cfg["or_minutes"] if a.setup == "orb"
             else "close above %s" % inr(a.level or 0))]
    rec = {"symbol": sym, "date": now.date().isoformat(), "setup": a.setup, "as_of": now.isoformat(),
           "interval": "5m", "source": ("TradingView chart bars" if Ctx.bars_file
                                        else "Yahoo Finance chart API (free, unofficial, may be delayed)")}
    if Ctx.bars_file and Ctx.bars_delay is not None:
        rec["feed_delay_s"] = Ctx.bars_delay
    if ph == "closed":
        lines.append("MARKET CLOSED: %s." % why)
        rec["status"] = "closed"
        return rec, lines
    if ph == "pre-open":
        lines.append("NOT OPEN YET: the session opens at 09:15 IST.")
        rec["status"] = "pre-open"
        return rec, lines
    day, prev, _ = load_day(sym, now)
    if not day:
        lines.append("NO DATA: no 5-minute bars for %s on %s in %s." % (
            sym, now.date(), "the TradingView bars supplied" if Ctx.bars_file else "Yahoo's data"))
        rec["status"] = "no-data"
        return rec, lines
    n_done = completed_bars(now.date(), now)
    ev = evaluate_entry(day, n_done, cfg, a.setup, a.level, a.min_volume_x)
    rec.update({k: ev[k] for k in ev if k != "or_bars"})
    rec["prev_close"] = prev
    for k in ("or_high", "or_low", "level"):
        if rec.get(k) is not None:
            rec[k] = round(rec[k], 2)
    if ev["status"] == "forming":
        lines.append("RANGE FORMING: the opening range completes at %s IST." % min_to_hhmm(OPEN_MIN + cfg["or_minutes"]))
        return rec, lines
    if ev["status"] == "no-data":
        lines.append("NO DATA: %s." % ev["reason"])
        return rec, lines
    lines.append("Opening range 09:15-%s: high %s, low %s." % (min_to_hhmm(OPEN_MIN + cfg["or_minutes"]),
                                                              inr(ev["or_high"]), inr(ev["or_low"])))
    lvl = ev["level"]
    if ev["status"] == "triggered":
        i = ev["entry_slot"]
        lines.append("TRIGGERED %s at %s: the %s bar closed above %s (+%.2f%%)."
                     % (ev["entry_time"], inr(ev["entry_price"]), min_to_hhmm(OPEN_MIN + i * BAR),
                        inr(lvl), (ev["entry_price"] / lvl - 1) * 100))
        age = OPEN_MIN + n_done * BAR - slot_close(i)
        last = max((k for k in day if k < n_done), default=i)
        if age >= BAR:
            lines.append("That was %d minutes ago; the last closed bar is %s. A late entry is a different trade."
                         % (age, inr(day[last]["c"])))
        if now_min(now) > hhmm_to_min(cfg["no_entries_after"]):
            lines.append("It is past your %s entry cutoff: this setup is no longer valid for a new entry."
                         % cfg["no_entries_after"])
            rec["stale"] = True
        lines.append("Nothing was placed. Next: set the stop and target BEFORE any entry: nse.py plan --write")
    elif ev["status"] == "expired":
        lines.append("EXPIRED: %s." % ev["reason"])
    else:
        if "last_close" in ev:
            d = ev["last_close"] - lvl
            lines.append("WAITING: last close %s (%s bar), %s %s the level %s (%+.2f%%)."
                         % (inr(ev["last_close"]), min_to_hhmm(OPEN_MIN + ev["last_slot"] * BAR), inr(abs(d)),
                            "under" if d <= 0 else "over", inr(lvl), d / lvl * 100))
        else:
            lines.append("WAITING: no completed bar after the range yet.")
        lines.append("Only a bar that CLOSES above the level counts. The bar now forming closes at %s."
                     % min_to_hhmm(OPEN_MIN + (n_done + 1) * BAR))
    have = max((k for k in day if k < n_done), default=None)
    if have is not None and n_done - 1 - have >= 1 and have < LAST_SLOT:
        lines.append("NOTE the last closed bar in the data is the %s bar: the feed is %d minutes behind the clock."
                     % (min_to_hhmm(OPEN_MIN + have * BAR), (n_done - 1 - have) * BAR))
        rec["feed_lag_min"] = (n_done - 1 - have) * BAR
    if Ctx.bars_file and Ctx.bars_delay:
        lines.append("NOTE this TradingView feed is delayed %d minutes: a trigger shows here that long after "
                     "it happened, so the entry price is already stale." % round(Ctx.bars_delay / 60))
    bt = band_text(sym, prev)
    if bt:
        lines.append(bt)
    lines.append(data_note())
    return rec, lines


def cmd_entry(a):
    cfg, sym = load_config(), norm(a.symbol)
    if a.setup == "level" and a.level is None:
        raise Stop("A level setup needs --level PRICE.")
    if not a.watch:
        now = now_ist()
        rec, lines = entry_report(sym, now, cfg, a)
        out(*lines)
        w = calendar_warning(now.date())
        if w:
            out("NOTE " + w)
        if a.write:
            write_json(spath("entry.json"), rec)
            out("Wrote %s." % spath("entry.json"))
        return 0 if rec.get("status") == "triggered" else 1
    if Ctx.now_arg or Ctx.offline:
        raise Stop("--watch runs on the live clock only.")
    until = hhmm_to_min(a.until or cfg["no_entries_after"])
    seen = -1
    while True:
        now = now_ist()
        rec, lines = entry_report(sym, now, cfg, a)
        n_done = completed_bars(now.date(), now)
        if n_done != seen:
            seen = n_done
            status_line = next((ln for ln in lines if ln.split(":")[0].split(" ")[0] in
                                ("WAITING", "TRIGGERED", "EXPIRED", "RANGE", "NOT", "MARKET", "NO")), lines[-1])
            out("%s  %s" % (now.strftime("%H:%M"), status_line))
            sys.stdout.flush()
        st = rec.get("status")
        if st == "triggered":
            write_json(spath("entry.json"), rec)
            out(*lines[1:], "Wrote %s." % spath("entry.json"))
            return 0
        if st in ("expired", "closed", "no-data") or now_min(now) > until:
            out("Stopped watching: %s." % (st if st != "waiting" else "past %s" % min_to_hhmm(until)))
            return 1
        nxt = OPEN_MIN + (max(n_done, 0) + 1) * BAR if st != "pre-open" else OPEN_MIN
        wait = (nxt - now_min(now)) * 60 - now.second + 20
        time.sleep(max(20, min(wait, 330)))


def cmd_plan(a):
    cfg, now = load_config(), now_ist()
    if a.show:
        p = read_json(spath("plan.json"))
        if not p:
            raise Stop("No plan yet. Run: nse.py plan --write")
        out(json.dumps(p, indent=1, ensure_ascii=False))
        return 0
    e = read_json(spath("entry.json"), {}) or {}
    sym = norm(a.symbol) if a.symbol else e.get("symbol")
    if not sym:
        raise Stop("No entry to plan from. Run `nse.py entry SYMBOL --write`, or give --symbol and --entry.")
    same = (not a.symbol) or norm(a.symbol) == e.get("symbol")
    entry = a.entry
    entry_time, entry_slot, setup = None, None, (e.get("setup") if same else None) or "level"
    or_high = a.or_high if a.or_high is not None else (e.get("or_high") if same else None)
    or_low = a.or_low if a.or_low is not None else (e.get("or_low") if same else None)
    date = now.date().isoformat()
    if entry is None:
        if not same or e.get("status") != "triggered":
            raise Stop("Refused: the entry has not triggered (%s). Give --entry PRICE to plan ahead."
                       % (e.get("status", "no entry file") if same else "no entry for %s" % sym))
        if e.get("date") != date:
            raise Stop("Refused: the entry in %s is for %s, not %s. Run `nse.py entry` again."
                       % (spath("entry.json"), e.get("date"), date))
        entry, entry_time, entry_slot = e["entry_price"], e["entry_time"], e["entry_slot"]
    flat = a.flat_by or cfg["flat_by"]
    if hhmm_to_min(flat) > LAST_RELIABLE_MIN + 15:
        raise Stop("Flat-by must be 15:30 IST or earlier.")
    if entry_time and hhmm_to_min(entry_time) >= hhmm_to_min(flat):
        raise Stop("Refused: the entry (%s) is at or after the flat-by time (%s)." % (entry_time, flat))
    atr = None
    atr_note = ""
    if a.stop.lower().startswith("atr:"):
        if entry_slot is None:
            raise Stop("An ATR stop needs a triggered entry from `nse.py entry --write`.")
        day, _, _ = load_day(sym, now)
        atr, n = atr_at(day, entry_slot)
        atr_note = " (ATR %s over %d bars)" % (inr(atr), n)
    raw, desc = stop_price(a.stop, entry, or_high, or_low, atr)
    p = make_plan(entry, raw, a.target, cfg["tick"])
    plan = {"symbol": sym, "date": date, "side": "long", "setup": setup, "entry": entry,
            "entry_time": entry_time, "entry_slot": entry_slot, "stop": p["stop"], "stop_rule": a.stop.lower(),
            "target": p["target"], "target_rule": a.target, "target_r": p["target_r"],
            "risk_per_share": p["risk_per_share"], "flat_by": flat, "or_high": or_high, "or_low": or_low,
            "prev_close": e.get("prev_close") if same else None, "created": now.isoformat()}
    out("Exit plan: %s long, %s%s" % (sym, now.strftime("%a %Y-%m-%d"),
                                     ", opening-range breakout" if setup == "orb" else ""))
    out("  Entry         %s%s" % (inr(entry), (" at %s IST" % entry_time) if entry_time else " (planned ahead)"))
    out("  Stop          %s  %s%s, rounded down to the %s tick" % (inr(p["stop"]), desc, atr_note, inr(cfg["tick"])))
    out("  Target        %s  %s" % (inr(p["target"]), p["target_desc"]))
    out("  Risk a share  %s (%.2f%% of the entry)" % (inr(p["risk_per_share"]), p["risk_per_share"] / entry * 100))
    out("  Reward:risk   %.2f" % p["target_r"])
    out("  Flat by       %s IST, win or lose: no overnight hold" % flat)
    bt = band_text(sym, plan["prev_close"])
    if bt:
        out("  " + bt)
        b = bands().get(sym)
        try:
            pct = float(b)
            if plan["prev_close"]:
                if p["target"] > plan["prev_close"] * (1 + pct / 100):
                    out("  NOTE the target is above today's upper price band: it cannot be reached today.")
                if p["stop"] < plan["prev_close"] * (1 - pct / 100):
                    out("  NOTE the stop is below today's lower price band: the stock would freeze before it.")
        except (TypeError, ValueError):
            pass
    out("A stop is a plan, not a guarantee: a gap, a fast market or a circuit freeze can fill past it.",
        "Tick size assumed %s; confirm the stock's tick with your broker. Set flat-by ahead of your "
        "broker's intraday auto square-off time." % inr(cfg["tick"]))
    if a.write:
        write_json(spath("plan.json"), plan)
        out("Wrote %s. Next: nse.py replay --write" % spath("plan.json"))
    return 0


def cmd_levels(a):
    """The plan as drawing instructions for a chart (JSON): one horizontal line per level."""
    plan, cfg = read_json(spath("plan.json")), load_config()
    if not plan:
        raise Stop("No plan yet. Run: nse.py plan --write")
    d = dt.date.fromisoformat(plan["date"])

    def ts(minute):
        return int(dt.datetime(d.year, d.month, d.day, minute // 60, minute % 60, tzinfo=IST).timestamp())
    t0 = ts(OPEN_MIN)
    lines = []
    if plan.get("or_high") is not None and plan.get("or_low") is not None:
        lines += [{"name": "Range high", "price": plan["or_high"], "color": "#2E86C1"},
                  {"name": "Range low", "price": plan["or_low"], "color": "#2E86C1"}]
    lines += [{"name": "Entry", "price": plan["entry"], "color": "#1B4F72"},
              {"name": "Stop", "price": plan["stop"], "color": "#C0392B"},
              {"name": "Target", "price": plan["target"], "color": "#17A589"}]
    for ln in lines:
        ln["time"] = t0
        ln["label"] = "%s %s %s" % (plan["symbol"], ln["name"], inr(ln["price"]))
    out(json.dumps({"symbol": plan["symbol"], "tv_symbol": "NSE:" + plan["symbol"], "date": plan["date"],
                    "resolution": "5", "session_open": t0, "range_end": ts(OPEN_MIN + int(cfg["or_minutes"])),
                    "entry_time": ts(hhmm_to_min(plan["entry_time"])) if plan.get("entry_time") else None,
                    "flat_by": ts(hhmm_to_min(plan["flat_by"])), "session_close": ts(CLOSE_MIN),
                    "lines": lines}, indent=1, ensure_ascii=False))
    return 0


def cmd_replay(a):
    cfg = load_config()
    plan = read_json(spath("plan.json"))
    if not plan:
        raise Stop("No plan yet. Run: nse.py plan --write")
    if plan.get("entry_slot") is None:
        if not a.entry_time:
            raise Stop("This plan has no entry bar. Give --entry-time HH:MM (the bar's close time).")
        plan["entry_slot"] = (hhmm_to_min(a.entry_time) - OPEN_MIN) // BAR - 1
        plan["entry_time"] = a.entry_time
    until = hhmm_to_min(a.until or plan.get("flat_by") or cfg["flat_by"])
    until = min(until, LAST_RELIABLE_MIN) if not a.until else until
    end_slot = end_slot_for(until)
    sym, pdate = plan["symbol"], dt.date.fromisoformat(plan["date"])
    _, bars = chart(sym, "60d")
    ses = sessions(bars)
    full = full_sessions(ses, pdate)
    if len(full) < MIN_SESSIONS:
        raise Stop("Refused: only %d full past sessions in Yahoo's 60 days of 5-minute bars (need %d)."
                   % (len(full), MIN_SESSIONS))
    past = [d for d in ses if d < pdate]
    mc = simulate(plan["entry"], plan["stop"], plan["target"], plan["entry_slot"], end_slot,
                  build_pool(full), a.replays, a.seed, a.window)
    hist = history(full, plan, cfg, end_slot)
    v = verdict(mc, plan["target_r"])
    out("%s %s: entry %s at %s, stop %s, target %s (%.2fR)."
        % (sym, plan["date"], inr(plan["entry"]), plan.get("entry_time"), inr(plan["stop"]),
           inr(plan["target"]), plan["target_r"]))
    out("%s replays of the rest of the session, %s to %s IST (%d five-minute bars), seed %d."
        % (format(mc["replays"], ","), plan.get("entry_time"), min_to_hhmm(slot_close(end_slot)), mc["bars"], mc["seed"]))
    out("Drawn from %s's own bars in %d full sessions, %s to %s (%d of the last %d sessions; the rest had a missing bar)."
        % (sym, len(full), full[0][0], full[-1][0], len(full), len(past)))
    out("  target first   %5.1f %%" % (mc["target_first"] * 100),
        "  stop first     %5.1f %%" % (mc["stop_first"] * 100),
        "  neither        %5.1f %%   still open at %s" % (mc["neither"] * 100, min_to_hhmm(slot_close(end_slot))),
        "  green          %5.1f %%   target first, or above the entry at the end" % (mc["green"] * 100),
        "  Price at %s: median %s, 90 %% of replays between %s and %s."
        % (min_to_hhmm(slot_close(end_slot)), inr(mc["close_median"]), inr(mc["close_p05"]), inr(mc["close_p95"])),
        "  Average R: %+.3f" % mc["avg_r"])
    if hist is None:
        out("History: not run (the plan is a custom level, not an opening-range breakout).")
    elif hist["fired"] == 0:
        out("History: the same rule did not fire in those %d sessions." % hist["sessions"])
    else:
        out("History: the same rule on each of those %d real sessions fired %d times: %d target, %d stop, "
            "%d neither. Average R %+.3f." % (hist["sessions"], hist["fired"], hist["target"], hist["stop"],
                                              hist["neither"], hist["avg_r"]))
    out(*v)
    out("A simulation built from the last 60 days, not a prediction and not an edge. Results, news, "
        "a halt or a circuit can do what those days never did. Odds ignore charges and slippage.", DATA_NOTE)
    if a.write:
        write_json(spath("replay.json"), {"plan": plan, "mc": mc, "history": hist, "verdict": v,
                                           "sessions_used": len(full), "until": min_to_hhmm(slot_close(end_slot))})
        out("Wrote %s. Next: nse.py size --write" % spath("replay.json"))
    return 0


def fresh_quote(sym, now):
    """A price under 15 minutes old on the live clock, else None."""
    if Ctx.offline or Ctx.now_arg:
        return None
    try:
        q = quote(sym)
    except Stop:
        return None
    age = (real_now() - q["time"]).total_seconds() / 60
    return q if 0 <= age <= FRESH_MINUTES else None


def cmd_size(a):
    cfg, now = load_config(), now_ist()
    plan = read_json(spath("plan.json"))
    if not plan:
        raise Stop("No plan yet. Run: nse.py plan --write")
    if plan["date"] != now.date().isoformat():
        raise Stop("Refused: the plan is for %s, not %s. Make a new one." % (plan["date"], now.date()))
    sym = plan["symbol"]
    if sym in [norm(b) for b in cfg.get("blocked") or []]:
        raise Stop("Refused: %s is on your blocked list." % sym)
    entry, src = plan["entry"], "the plan's entry"
    q = None if a.no_quote else fresh_quote(sym, now)
    if q and q["price"] > entry:
        entry, src = q["price"], "the latest price at %s IST" % q["time"].strftime("%H:%M")
    if entry <= plan["stop"]:
        raise Stop("Refused: the price is at or below the stop.")
    rr = (plan["target"] - entry) / (entry - plan["stop"])
    if plan["target"] <= entry:
        raise Stop("Refused: the price (%s) is already at or above the target: the move has happened." % inr(entry))
    if cfg.get("min_reward_risk") is not None and rr + 1e-9 < cfg["min_reward_risk"]:
        raise Stop("Refused: reward:risk is %.2f at %s, under your minimum %g." % (rr, inr(entry), cfg["min_reward_risk"]))
    qty, limits, decider = size_position(cfg, entry, plan["stop"])
    risk = entry - plan["stop"]
    out("Sizing %s long at %s (%s), stop %s: risk %s a share." % (sym, inr(entry), src, inr(plan["stop"]), inr(risk)))
    for name, n, how in limits:
        out("  %-13s %-46s %6d shares%s" % (name, how, n, "  <- decides it" if name == decider else ""))
    if qty <= 0:
        raise Stop("Refused: zero shares fit. The stop is too far for your max loss, or the budget too small.")
    loss = qty * risk
    out("%d shares = %s. Max loss at the stop: %d x %s = %s. Reward:risk %.2f."
        % (qty, inr(qty * entry), qty, inr(risk), inr(loss), rr))
    power, lev = buying_power(cfg)
    out("That max loss is %.2f%% of your %s capital." % (loss / cfg["budget"] * 100, inr(cfg["budget"], 0)))
    if lev == 1:
        out("No margin or leverage is assumed: this is sized as cash.")
    else:
        out("Position is %.2fx your capital (your limit: %gx). Margin at %gx: about %s. Your broker's margin for "
            "this stock (VAR + ELM) may be higher, which lowers the size: check it there."
            % (qty * entry / cfg["budget"], lev, lev, inr(qty * entry / lev)),
            "With leverage a gap or slippage past the stop costs more than the max loss shown, in rupees and "
            "as a share of capital.")
    out(COST_NOTE)
    order = {"symbol": sym, "exchange": "NSE", "side": "buy", "qty": qty, "type": "market",
             "product": "intraday", "stop": plan["stop"], "target": plan["target"], "paper": True,
             "leverage": lev, "position_value": round(qty * entry, 2),
             "capital_multiple": round(qty * entry / cfg["budget"], 2),
             "why": "%s: %d shares, bound by %s (%d x %s = %s at the stop)"
                    % (sym, qty, decider, qty, inr(risk), inr(loss)),
             "plan": {"date": plan["date"], "entry": plan["entry"], "sized_at": entry, "stop": plan["stop"],
                      "target": plan["target"], "risk_per_share": round(risk, 2), "max_loss": round(loss, 2),
                      "setup": plan.get("setup"), "entry_time": plan.get("entry_time"), "flat_by": plan["flat_by"]}}
    if a.write:
        write_json(spath("orders.json"), {"created": now.isoformat(), "paper": True, "orders": [order]})
        out("Wrote a HYPOTHETICAL paper ticket to %s. Nothing was placed. Next: nse.py risk" % spath("orders.json"))
    return 0


def journal_today(now):
    j = read_json(spath("journal.json"), []) or []
    return [x for x in j if x.get("date") == now.date().isoformat()]


def cmd_risk(a):
    cfg, now = load_config(), now_ist()
    doc = read_json(spath("orders.json"))
    if not doc or not doc.get("orders"):
        raise Stop("No proposed order. Run: nse.py size --write")
    jt = journal_today(now)
    verdicts, blocked = [], 0
    for i, o in enumerate(doc["orders"], 1):
        q = None if a.no_quote else fresh_quote(o.get("symbol", ""), now) if o.get("symbol") else None
        blocks, warns, f = check_order(o, cfg, now, jt, q["price"] if q else None)
        ok = not blocks
        blocked += not ok
        out("%s #%d buy %s %s shares" % ("PASS " if ok else "BLOCK", i, o.get("symbol"), o.get("qty")))
        if f:
            out("        entry %s (%s), stop %s, target %s: risk %s a share"
                % (inr(f["entry"]), f["entry_from"], inr(o["stop"]), inr(o["target"]) if o.get("target") else "none", inr(f["risk"])))
            lim = cfg.get("max_loss_per_trade")
            out("        max loss %s (limit %s)%s" % (inr(f["max_loss"]), inr(lim) if lim else "not set",
                ", reward:risk %.2f" % f["reward_risk"] if f.get("reward_risk") is not None else ""))
            out("        today before this: %d trade(s) logged, %s at risk" % (f["day_trades"], inr(f["day_loss"])))
        for b in blocks:
            out("      - " + b)
        for w in warns:
            out("      ! " + w)
        verdicts.append({"order": i, "symbol": o.get("symbol"), "qty": o.get("qty"), "pass": ok,
                         "blocks": blocks, "warnings": warns})
    out("%d passed, %d blocked at %s. A PASS is a rules check on a paper ticket, not a recommendation and "
        "not an order." % (len(verdicts) - blocked, blocked, head_line(now)), COST_NOTE)
    if not a.no_write:
        write_json(spath("state", "risk.json"), {"at": now.isoformat(), "verdicts": verdicts})
    return 1 if blocked else 0


def cmd_journal(a):
    now = now_ist()
    path = spath("journal.json")
    j = read_json(path, []) or []
    if a.action == "add":
        doc = read_json(spath("orders.json"))
        if not doc or not doc.get("orders"):
            raise Stop("No proposed order to log. Run: nse.py size --write")
        o = doc["orders"][0]
        rec = {"date": now.date().isoformat(), "time": now.strftime("%H:%M"), "symbol": o["symbol"],
               "qty": o["qty"], "entry": o["plan"]["sized_at"], "stop": o["stop"], "target": o["target"],
               "max_loss": o["plan"]["max_loss"], "paper": True}
        j.append(rec)
        write_json(path, j)
        out("Logged a PAPER trade: buy %d %s, max loss %s. Nothing was placed." % (rec["qty"], rec["symbol"], inr(rec["max_loss"])))
        return 0
    today = [x for x in j if x.get("date") == now.date().isoformat()]
    out("%d paper trade(s) logged today, %s at risk at the stops; %d in the journal in all."
        % (len(today), inr(sum(x.get("max_loss", 0) for x in today)), len(j)))
    for x in j[-a.show:]:
        out("  %s %s  buy %d %-12s entry %s stop %s target %s  max loss %s"
            % (x["date"], x["time"], x["qty"], x["symbol"], inr(x["entry"]), inr(x["stop"]), inr(x["target"]), inr(x["max_loss"])))
    return 0


def cmd_quote(a):
    prices = read_json(spath("prices.json"), {}) or {}
    for k, s in enumerate(a.symbols):
        sym = norm(s)
        q = quote(sym)
        age = (real_now() - q["time"]).total_seconds() / 60
        chg = (" %+.2f%% vs previous close %s" % ((q["price"] / q["prev"] - 1) * 100, inr(q["prev"]))) if q["prev"] else ""
        out("%-12s %s at %s (%s)%s" % (sym, inr(q["price"]), q["time"].strftime("%a %Y-%m-%d %H:%M IST"),
                                       "%d min ago" % age if age < 120 else "last session", chg))
        prices[sym] = {"price": q["price"], "time": q["time"].isoformat()}
        if k + 1 < len(a.symbols):
            time.sleep(PAUSE)
    out(DATA_NOTE)
    if a.write:
        write_json(spath("prices.json"), prices)
    return 0


def cmd_alerts(a):
    now = now_ist()
    path, spath_state = spath("alerts.json"), spath("state", "alerts.json")
    rules = read_json(path, []) or []
    if a.action == "add":
        new = []
        if a.from_plan:
            p = read_json(spath("plan.json"))
            if not p:
                raise Stop("No plan yet. Run: nse.py plan --write")
            new = [{"id": "%s-stop" % p["symbol"].lower(), "symbol": p["symbol"], "type": "below", "price": p["stop"], "date": p["date"], "label": "stop"},
                   {"id": "%s-target" % p["symbol"].lower(), "symbol": p["symbol"], "type": "above", "price": p["target"], "date": p["date"], "label": "target"},
                   {"id": "%s-flat" % p["symbol"].lower(), "symbol": p["symbol"], "type": "time", "at": p["flat_by"], "date": p["date"], "label": "flat by"}]
        elif a.symbol and (a.above is not None or a.below is not None):
            typ, px = ("above", a.above) if a.above is not None else ("below", a.below)
            new = [{"id": "%s-%s-%g" % (norm(a.symbol).lower(), typ, px), "symbol": norm(a.symbol), "type": typ,
                    "price": px, "date": now.date().isoformat(), "label": typ}]
        else:
            raise Stop("Use: nse.py alerts add --from-plan, or --symbol S --above X / --below X.")
        ids = {r["id"] for r in new}
        rules = [r for r in rules if r["id"] not in ids] + new
        write_json(path, rules)
        for r in new:
            out("Added %s: %s %s %s on %s." % (r["id"], r["symbol"], r["label"],
                                             inr(r["price"]) if "price" in r else r["at"] + " IST", r["date"]))
        return 0
    if a.action == "list":
        for r in rules:
            out("  %-22s %-12s %-6s %s  %s" % (r["id"], r["symbol"], r["type"],
                                               inr(r["price"]) if "price" in r else r["at"], r["date"]))
        out("%d rule(s)." % len(rules))
        return 0
    rang = read_json(spath_state, {}) or {}
    todays = [r for r in rules if r.get("date") == now.date().isoformat()]
    hit, px = [], {}
    for r in todays:
        key = "%s@%s" % (r["id"], r["date"])
        if key in rang:
            continue
        if r["type"] == "time":
            if now_min(now) >= hhmm_to_min(r["at"]):
                hit.append("ALERT %s %s: it is %s IST (set for %s). If a paper position is still open, close it now."
                           % (r["symbol"], r["label"], now.strftime("%H:%M"), r["at"]))
                rang[key] = now.isoformat()
            continue
        if r["symbol"] not in px:
            try:
                px[r["symbol"]] = quote(r["symbol"])["price"]
            except Stop as e:
                out("No quote for %s: %s" % (r["symbol"], e))
                continue
        p = px[r["symbol"]]
        if (r["type"] == "above" and p >= r["price"]) or (r["type"] == "below" and p <= r["price"]):
            hit.append("ALERT %s %s: price %s is %s %s." % (r["symbol"], r["label"], inr(p),
                                                            "at or above" if r["type"] == "above" else "at or below", inr(r["price"])))
            rang[key] = now.isoformat()
    write_json(spath_state, rang)
    out(*(hit or ["Nothing hit. %d rule(s) watched today%s." % (len(todays), "".join(", %s %s" % (s, inr(p)) for s, p in px.items()))]))
    if Ctx.now_arg:
        out("--now pins the clock only: prices are the latest quotes, not that moment's.")
    out("A check reads the latest free quote; a price can pass a level between two checks. " + DATA_NOTE)
    return 0 if hit else 1


def cmd_news(a):
    sym, now = norm(a.symbol), now_ist()
    frm = (now.date() - dt.timedelta(days=a.days)).strftime("%d-%m-%Y")
    to = now.date().strftime("%d-%m-%Y")
    q = urllib.parse.quote(sym)
    out("%s  exchange filings and dates, %s" % (sym, head_line(now)))
    try:
        qq = quote(sym)
        if qq["prev"]:
            mv = (qq["price"] / qq["prev"] - 1) * 100
            out("Price %s at %s, %+.2f%% vs previous close %s%s"
                % (inr(qq["price"]), qq["time"].strftime("%a %H:%M IST"), mv, inr(qq["prev"]),
                   "  MOVING" if abs(mv) >= 3 else ""))
    except Stop as e:
        out("Price: %s" % e)
    try:
        bm = json.loads(nse_get(NSE_API + "corporate-board-meetings?index=equities&symbol=" + q))
        up = []
        for x in bm if isinstance(bm, list) else []:
            try:
                d = dt.datetime.strptime(x.get("bm_date", ""), "%d-%b-%Y").date()
            except ValueError:
                continue
            if d >= now.date():
                up.append((d, x.get("bm_purpose", "")))
        if up:
            for d, purpose in sorted(set(up)):
                days = (d - now.date()).days
                out("UPCOMING board meeting %s (%s): %s%s" % (d, "today" if days == 0 else "in %d day(s)" % days, purpose,
                    "  <- results can gap the stock past any stop" if "result" in purpose.lower() else ""))
        else:
            out("No upcoming board meeting on NSE's list.")
    except (Stop, ValueError) as e:
        out("Board meetings: not available (%s). Not checked." % e)
    try:
        ann = json.loads(nse_get(NSE_API + "corporate-announcements?index=equities&symbol=%s&from_date=%s&to_date=%s" % (q, frm, to)))
        ann = ann if isinstance(ann, list) else []
        out("%d announcement(s) to NSE in the last %d days:" % (len(ann), a.days))
        for x in ann[:a.show]:
            text = " ".join(str(x.get("attchmntText") or "").split())
            out("  %s  %s: %s" % (x.get("an_dt", "?"), x.get("desc", ""), text[:160] + ("..." if len(text) > 160 else "")))
            if x.get("attchmntFile"):
                out("      %s" % x["attchmntFile"])
        if len(ann) > a.show:
            out("  ... and %d more" % (len(ann) - a.show))
    except (Stop, ValueError) as e:
        out("Announcements: not available (%s). Not checked." % e)
    out("Filings are what the company told the exchange. Read the filing before relying on a summary. "
        "No headlines feed is included: Yahoo's is empty for NSE symbols.")
    return 0


def cmd_config(a):
    path = spath("config.json")
    cur = read_json(path, {}) or {}
    sets = {"budget": a.budget, "max_loss_per_trade": a.max_loss, "max_daily_loss": a.max_daily_loss,
            "max_trades_per_day": a.max_trades, "min_reward_risk": a.min_rr, "cash_buffer_pct": a.cash_buffer,
            "max_position_pct": a.max_position, "leverage": a.leverage, "flat_by": a.flat_by,
            "no_entries_after": a.no_entries_after,
            "no_entries_before": a.no_entries_before, "tick": a.tick}
    changed = {k: v for k, v in sets.items() if v is not None}
    for k in ("flat_by", "no_entries_after", "no_entries_before"):
        if k in changed:
            hhmm_to_min(changed[k])
    if "leverage" in changed and changed["leverage"] < 1:
        raise Stop("Leverage must be 1 or more (1 = cash).")
    if a.block:
        changed["blocked"] = sorted(set((cur.get("blocked") or []) + [norm(s) for s in a.block.replace(",", " ").split()]))
    if changed:
        cur.update(changed)
        write_json(path, cur)
        out("Saved to %s: %s" % (path, ", ".join("%s=%s" % kv for kv in changed.items())))
    cfg = dict(DEFAULTS)
    cfg.update(cur)
    out("Config (%s):" % path)
    for k in DEFAULTS:
        out("  %-20s %s%s" % (k, cfg[k] if cfg[k] is not None else "not set", "" if k in cur else "  (default)"))
    if float(cfg.get("leverage") or 1) > 1:
        out("Leverage %gx: buying power %s. This is your setting, not a check of what your broker allows for a "
            "given stock." % (cfg["leverage"], inr(cfg["budget"] * cfg["leverage"], 0) if cfg.get("budget") else "needs a budget"))
    out("Budget, max loss per trade, leverage and the daily limits are yours to set; nothing is assumed. Paper only.")
    return 0


# ------------------------------------------------------------------ CLI

def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--now", help='pin the clock: "YYYY-MM-DD HH:MM" IST (replays a past session)')
    common.add_argument("--offline", help="folder of saved Yahoo JSON files instead of the network")
    common.add_argument("--dir", default="trader-nse", help="state folder (default trader-nse)")
    common.add_argument("--bars", help="JSON file of 5-minute bars read from a TradingView chart "
                        "({symbol, rows: [[time, open, high, low, close, volume], ...]}); used by entry and plan")
    common.add_argument("--bars-delay", type=int, help="that chart feed's delay in seconds (0 = real time)")
    p = argparse.ArgumentParser(prog="nse.py", description="Intraday research tools for NSE cash equities. "
                                "Analysis and paper trading only.")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd")

    def add(name, fn, help_):
        sp = sub.add_parser(name, parents=[common], help=help_)
        sp.set_defaults(fn=fn)
        return sp
    add("clock", cmd_clock, "is NSE open, and when next")
    sp = add("holidays", cmd_holidays, "the NSE holiday list in use")
    sp.add_argument("--refresh", action="store_true", help="fetch the current list from NSE")
    sp = add("universe", cmd_universe, "download index constituents from NSE")
    sp.add_argument("--index", choices=sorted(INDEX_FILES), default="nifty200")
    for name, fn, help_ in (("scan", cmd_scan, "daily-close setups over the universe"),
                            ("orb", cmd_orb, "opening-range breakouts so far today")):
        sp = add(name, fn, help_)
        sp.add_argument("--symbols", help="comma-separated NSE symbols instead of the universe")
        sp.add_argument("--watchlist", action="store_true", help="scan the saved watchlist only")
        sp.add_argument("--show", type=int, default=15)
        sp.add_argument("--no-write", action="store_true")
        if name == "scan":
            sp.add_argument("--min-price", type=float, default=20.0)
            sp.add_argument("--min-volume", type=int, default=100000)
        else:
            sp.add_argument("--at", help="cut the clock at HH:MM IST")
            sp.add_argument("--max-confirm", type=int, default=50)
    sp = add("entry", cmd_entry, "waiting / triggered / expired for one symbol")
    sp.add_argument("symbol")
    sp.add_argument("--setup", choices=("orb", "level"), default="orb")
    sp.add_argument("--level", type=float)
    sp.add_argument("--min-volume-x", type=float)
    sp.add_argument("--write", action="store_true")
    sp.add_argument("--watch", action="store_true", help="poll each closed bar until it triggers or expires")
    sp.add_argument("--until", help="stop watching at HH:MM IST")
    sp = add("plan", cmd_plan, "stop, target and flat-by, set before the entry")
    sp.add_argument("--stop", default="or-mid", help="or-mid | or-low | price:X | pct:X | atr:K")
    sp.add_argument("--target", default="2R", help="2R | 1R | 1.5R | price:X")
    sp.add_argument("--symbol")
    sp.add_argument("--entry", type=float)
    sp.add_argument("--or-high", type=float)
    sp.add_argument("--or-low", type=float)
    sp.add_argument("--flat-by")
    sp.add_argument("--write", action="store_true")
    sp.add_argument("--show", action="store_true")
    add("levels", cmd_levels, "the plan as chart drawing instructions (JSON)")
    sp = add("replay", cmd_replay, "10,000 seeded replays of the rest of the session, plus the history")
    sp.add_argument("--replays", type=int, default=10000)
    sp.add_argument("--seed", type=int, default=19)
    sp.add_argument("--window", type=int, default=2)
    sp.add_argument("--until", help="end each replay at HH:MM IST (default: the plan's flat-by, 15:15 at most)")
    sp.add_argument("--entry-time", help="for a planned-ahead entry: the entry bar's close time")
    sp.add_argument("--write", action="store_true")
    sp = add("size", cmd_size, "whole shares that fit your max loss")
    sp.add_argument("--no-quote", action="store_true")
    sp.add_argument("--write", action="store_true")
    sp = add("risk", cmd_risk, "PASS or BLOCK against your limits")
    sp.add_argument("--no-quote", action="store_true")
    sp.add_argument("--no-write", action="store_true")
    sp = add("journal", cmd_journal, "log of paper trades (feeds the daily limits)")
    sp.add_argument("action", nargs="?", choices=("add", "list"), default="list")
    sp.add_argument("--show", type=int, default=10)
    sp = add("quote", cmd_quote, "latest free quote")
    sp.add_argument("symbols", nargs="+")
    sp.add_argument("--write", action="store_true")
    sp = add("alerts", cmd_alerts, "stop / target / flat-by alerts, each ringing once")
    sp.add_argument("action", nargs="?", choices=("add", "check", "list"), default="check")
    sp.add_argument("--from-plan", action="store_true")
    sp.add_argument("--symbol")
    sp.add_argument("--above", type=float)
    sp.add_argument("--below", type=float)
    sp = add("news", cmd_news, "NSE announcements, board-meeting dates and today's move")
    sp.add_argument("symbol")
    sp.add_argument("--days", type=int, default=7)
    sp.add_argument("--show", type=int, default=8)
    sp = add("config", cmd_config, "show or set your limits")
    sp.add_argument("--budget", type=float)
    sp.add_argument("--max-loss", type=float)
    sp.add_argument("--max-daily-loss", type=float)
    sp.add_argument("--max-trades", type=int)
    sp.add_argument("--min-rr", type=float)
    sp.add_argument("--cash-buffer", type=float)
    sp.add_argument("--max-position", type=float)
    sp.add_argument("--leverage", type=float, help="intraday leverage you plan to use (1 = cash)")
    sp.add_argument("--flat-by")
    sp.add_argument("--no-entries-after")
    sp.add_argument("--no-entries-before")
    sp.add_argument("--tick", type=float)
    sp.add_argument("--block", help="symbols never to trade")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if not getattr(a, "fn", None):
        build_parser().print_help()
        return 2
    Ctx.offline, Ctx.sdir, Ctx.now_arg = a.offline, a.dir, a.now
    Ctx.bars_file, Ctx.bars_delay = a.bars, a.bars_delay
    _hol.clear()
    try:
        return a.fn(a)
    except Stop as e:
        print(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
