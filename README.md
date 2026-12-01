# NSE Day Trader

Intraday research tools for NSE cash equities, in one standard-library Python
file. **Analysis and paper trading only: nothing here can place an order.**

It is an NSE re-implementation of the method in Jake Schincariol's
[Day Trader skill pack](https://github.com/Jakeschincariol/day-trader-skill)
(MIT): scan, time the entry on closed 5-minute bars, set the stop and target
before the entry, replay the rest of the session 10,000 times, size to a
stated max loss, check against stated limits. The code is new; the method and
much of the wording are his.

```
scan / orb -> news -> entry -> plan -> replay -> size -> risk      (one trade idea)
alerts: stop, target, flat-by                                     (while a paper trade is open)
```

## Commands

```bash
python3 nse.py clock                         # is NSE open, next session
python3 nse.py universe --index nifty200     # nifty50 | nifty100 | nifty200 | nifty500
python3 nse.py scan                          # daily-close setups over the universe
python3 nse.py orb                           # opening-range breakouts so far today
python3 nse.py news RELIANCE                 # NSE announcements, board-meeting dates, today's move
python3 nse.py entry RELIANCE --write        # waiting / triggered / expired
python3 nse.py plan --write                  # stop (or-mid), target (2R), flat-by
python3 nse.py replay --write                # 10,000 seeded replays + the real history
python3 nse.py config --budget 200000 --max-loss 1000 --max-daily-loss 3000 --max-trades 3
python3 nse.py size --write                  # whole shares that fit the max loss
python3 nse.py risk                          # PASS / BLOCK
python3 nse.py journal add                   # log the paper trade (feeds the daily limits)
python3 nse.py alerts add --from-plan        # then: python3 nse.py alerts check
python3 nse.py quote RELIANCE TCS
python3 nse.py holidays --refresh            # pull the current list from NSE
```

Every command takes `--now "YYYY-MM-DD HH:MM"` (IST) to replay a past session
from Yahoo's last 60 days, `--offline DIR` to read saved Yahoo files, and
`--dir` for the state folder (default `trader-nse/`).

## TradingView (optional)

The tool can take the day's 5-minute bars from a TradingView chart instead of
Yahoo, so the range and trigger match what is on your screen, and it can hand
the plan back as lines to draw.

```bash
python3 nse.py entry HAL --bars tv-HAL.json --bars-delay 0 --write   # bars exported from the chart
python3 nse.py plan --write
python3 nse.py levels                                                # JSON: range, entry, stop, target lines
```

`--bars` wants `{"symbol": "NSE:HAL", "resolution": "5", "rows": [[time, open, high, low, close, volume], ...]}`
with unix-second bar open times. `--bars-delay` is that feed's delay in
seconds; a delayed feed is said in the output, and a trigger read from it is
already that old. The replay still draws its 60 days from Yahoo. Driving the
TradingView app (switching the chart, reading bars, drawing lines) is done by
the assistant through a TradingView connection, not by this file.

## What is NSE-specific

| | |
| --- | --- |
| Session | 09:15 to 15:30 IST, 75 five-minute bars. Opening range = first 15 minutes (09:15, 09:20, 09:25 bars). |
| Calendar | NSE capital-market holidays for 2026, from NSE's holiday API and circulars NSE/CMTR/71775 and NSE/CMTR/72260 (read 2026-11-29). A year with no list is flagged, never guessed; `holidays --refresh` fetches the current list. Special sessions (Budget day, Muhurat) are not modelled. |
| Universe | Index constituents from nsearchives.nseindia.com (series EQ). Default Nifty 200. |
| Prices | Yahoo Finance `SYMBOL.NS`. Free, unofficial, may be delayed. Checked against NSE's bhavcopy for Fri 2026-11-27 on six symbols: last prices matched; Yahoo's 5-minute highs, lows and opens were sometimes a few ticks inside the exchange's (it can miss extreme prints), so a range level can differ slightly from your broker's chart. |
| Missing bars | Yahoo's NSE feed has no 15:20 bar and often no 15:25 bar. Replays and history stop at 15:15 at the latest and use only sessions with every bar from 09:15 to 15:10. |
| Defaults | Entry window 09:30 to 14:30, flat by 15:10. These are conventions: set flat-by ahead of your broker's intraday auto square-off. |
| Money | Rupees, whole shares. Sized as cash unless you set `config --leverage X`; then buying power is budget x leverage, and the output shows the position as a multiple of capital and the margin at that leverage. It does not check your broker's actual margin for a stock. Charges and slippage are excluded and said so. |
| Tick | Stops round down to a 0.05 tick by default. NSE tick sizes vary by price: confirm with your broker and set `--tick`. |
| Price bands | From NSE's `sec_list.csv`. A target above the upper band or a stop below the lower band is flagged. |
| Filings | NSE corporate announcements and board meetings. No headline feed: Yahoo's is empty for NSE symbols. |

## Rules it keeps

- Budget, max loss per trade and the daily limits are never assumed. `size`
  refuses until you set them.
- A scan hit "matched a rule". It is never called a buy.
- Only a bar that has **closed** above the level triggers an entry.
- The replay prints its seed and is a simulation of the last 60 days, not a
  prediction and not evidence of an edge.
- Long side only. No options, futures or shorts. Leverage only if you set it.
- No broker code, no keys, no order route.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

49 offline tests on real Yahoo data for HAL.NS (60 days of 5-minute bars to
Fri 2026-11-27).

## Not financial advice

Software that reads public data and does arithmetic. Most people who day
trade lose money. Check anything that matters against your broker.

MIT. See LICENSE.
