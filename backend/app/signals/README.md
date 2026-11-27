# NIFTY option signal wing

It watches the live NIFTY option market, publishes buy signals from a fixed rule, and follows them with alerts so
that a person can trade them by hand. **It never places, changes or cancels an order. You do.**

## Read this first

- **The signals are unproven. Current tests show no edge. You can lose money, including the whole premium of a
  trade, and costs come on top. This is not financial advice.** Every signal is labelled `UNPROVEN`.
- **Your stop order at the broker is the protection.** Prices are sampled (every 3 seconds while something is
  open), and alerts can be late, wrong or missing.
- **The app's halt button does not stop this wing.** Use `python -m app.signals stop`.
- **The computer must stay awake and online** during market hours, with the run window open. Turn off sleep and
  hibernation for that time, keep a laptop on power with the lid open, and watch out for update restarts. When the
  computer sleeps, nothing is watched.
- Run a **dry run for a full market day**, and read it, before hand trading.

## Setup

All commands are run in PowerShell from the `backend` folder of the repository. You need Python 3.12 and the
packages in `requirements.txt`:

```powershell
cd backend
python -m pip install -r requirements.txt
```

Keys go in `backend/.env`. Never commit that file, share it or paste it anywhere. The file must also hold the app's
two required settings, `ZERODHA_API_KEY` and `ZERODHA_API_SECRET`; this wing does not use them.

### 1. Groww keys (market data, read only)

1. Groww's Trade API must be active on your account.
2. On Groww's Trade API keys page, create a **TOTP** token. It gives a token and a TOTP secret (shown as text or a
   QR code).
3. Add to `backend/.env`:

```
GROWW_API_KEY=your-totp-token
GROWW_TOTP_SECRET=your-totp-secret
```

### 2. Telegram (alerts to your phone; needed for hand trading only)

1. In Telegram, open **@BotFather**, send `/newbot`, follow the questions and copy the **bot token**.
2. Open your new bot's chat and press **Start**, then send it any message.
3. Find your **chat id**: in a private browser window open
   `https://api.telegram.org/bot<your token>/getUpdates` and read the number at `"chat":{"id":...}`. If the result
   is empty, send the bot another message and reload.
   **That address contains your bot token.** Anyone who has it can control the bot. Do not share or screenshot it,
   close the private window afterwards, and if it may have leaked, send `/revoke` to @BotFather and use the new token.
4. Add to `backend/.env`:

```
TELEGRAM_BOT_TOKEN=your-bot-token
TELEGRAM_CHAT_ID=your-chat-id
```

5. Run `python -m app.signals test-alert` and check that the message is on your phone. Make sure that chat is not
   muted.

### 3. Market holidays and limits

- `config/market_holidays.yaml` must list the exchange's holidays for the current year. `run` and `record` refuse to
  start without them.
- `config/signals.yaml` holds the settings. **No money limit is set as shipped**: `max_premium` (the most one signal
  may lose, compared with its full premium) and `daily_loss_stop` are `null`. Set them in rupees before hand trading
  if you want them. A daily loss stop smaller than one premium blocks every signal. Restart `run` after a change.

## Rolling it out

1. `python -m app.signals record` for part of a market day. Each line should show an index price and usable quotes.
2. `python -m app.signals run` (dry run) for one full market day. Read the decisions with `status`.
3. Set up Telegram and run `test-alert`.
4. Only when the dry run shows sensible signals: `python -m app.signals run --hand-trading`.

## Commands

| Command | What it does |
|---|---|
| `python -m app.signals record` | Saves a snapshot of the option market every minute while it is open. Makes no signals and watches nothing. |
| `python -m app.signals run` | **Dry run.** Decides every minute, records and prints, watches what is open. Sends nothing to your phone. Every signal and alert says `DRY RUN, do not trade`. |
| `python -m app.signals run --hand-trading` | The same with alerts to your phone, for real trading by hand. The flag must be typed in full. |
| `python -m app.signals test-alert` | Sends one test message to your phone. |
| `python -m app.signals status` | What holds the lock, the kill switch, today's decisions, signals and your reports. Changes nothing. |
| `python -m app.signals took SIGNAL_ID PRICE` | "I bought it at this price." |
| `python -m app.signals skipped SIGNAL_ID` | "I did not trade it." |
| `python -m app.signals closed SIGNAL_ID PRICE` | "I sold what I took, at this price." |
| `python -m app.signals stop` | Kill switch on: no new signal is published. Tells your phone. |
| `python -m app.signals resume` | Kill switch off. |

Exit code 0 means done, 2 means refused or failed, 130 means stopped with Ctrl+C.

Only one `run` or `record` works at a time. Open a second PowerShell window for the other commands; they work while
`run` is going. Stop `run` with Ctrl+C. It also ends by itself after the market closes, so start it again each day.

### When it refuses to start

- **"another process holds the lock (PID ...)"**: a `run` or `record` is going. If you are sure that process is gone
  (its window was closed, or the computer restarted), delete `data/signals/run.lock` and start again. In PowerShell,
  `Get-Process -Id <PID>` shows whether it exists.
- **Hand trading refuses** without both Telegram settings, or when the start-up test message does not arrive. Nothing
  is watching then: if you hold a position, manage it yourself.
- **"set GROWW_API_KEY and GROWW_TOTP_SECRET"**: the keys are missing, or the command was not run from `backend`.

## A trading day

1. Before 09:15 India time: `cd backend`, then `python -m app.signals run --hand-trading`. Check that the test
   message and "Watcher restarted" reach your phone.
2. A `SIGNAL` arrives. Decide. The buy limit is good for 3 minutes.
3. **If you buy:** place your own stop order with the broker at once, then report `took SIGNAL_ID PRICE` **right
   away** (it is refused once the system has expired or closed the signal; see below). Within a minute `YOUR LEVELS`
   arrives with the stop and target worked out from your price. Change your stop order to that stop; do not add a
   second one. **If `YOUR LEVELS` does not arrive, nothing is watching.**
4. **If you do not buy:** report `skipped SIGNAL_ID`.
5. **When you sell:** first check you still hold it, cancel your stop order, check it shows cancelled (if it shows
   filled, do **not** sell), then sell. Then report `closed SIGNAL_ID PRICE`.
6. **Report the close as soon as you have sold.** Until you do, no new signal is published.

Selling an option you do not hold opens a short position with an open-ended loss. A stop order left waiting after
you have sold can do the same. Always check your broker's order book.

### Rules for reports

A refused report changes nothing and the command says why. Refused:

- an unknown id, a blocked signal or a baseline record;
- a signal from an earlier day (India time), except `closed` for a position you reported with `took` and have not
  closed;
- a price that is not a number above 0 (write `140.55`, without commas);
- a price too far from the signal's limit: `took` must be from 0.5 to 1.5 times the limit, `closed` at most 10 times
  the limit. The refusal names the allowed range;
- `took` or `skipped` after the signal expired, or after the system closed it (see below);
- `took` twice, `skipped` after `took`, or anything after `closed` or `skipped`;
- `closed` without `took`.

A position reported with `took` blocks every new signal (`owner_position_open`) until you report `closed`. You can
report that close on a later day too; the command says it was recorded late. Nothing watches a position after the day
of its signal. `status` and the start of `run` name any position still open.

There is no way to correct a report. A mistake inside the allowed range is recorded as typed, so check the id and the
price before pressing Enter.

### `took` is refused once the system has expired or closed the signal

This happens when the buy limit ended and the system did not count the signal as bought, or when the system's own
record already reached its target, stop, index level or exit time before your report. It can happen within seconds of
a signal.

**If you bought it anyway, nothing watches that position.** No levels and no further alerts come for it, it does not
block the next signal, and the daily loss stop does not see your prices. `closed` is refused too, as there is no
`took` to close. What you must do:

1. Check whether your stop order has filled. If you still hold the option, make sure **one** stop order is waiting at
   the broker at the signal's stop (do not add a second).
2. Run `python -m app.signals stop`, so that no new signal is published while you hold it.
3. Manage and sell it yourself, by 15:10: cancel the stop order, check it shows cancelled (if it shows filled, do
   **not** sell), then sell.
4. Run `python -m app.signals resume` once you hold nothing.

If you do not hold it, cancel any order still waiting for it.

## Messages and what to do

In every case: sell **only if you still hold it** (check that your stop order has not filled), and cancel your stop
order first. An alert that says "based on the system's own fill" follows the price the system took for itself,
because you have not reported one. If you did not buy, do not buy or sell: cancel any order still waiting for it.

"Report `closed`" below applies to a signal you reported with `took`. Without that report, `closed` is refused and
there is nothing to clear.

| Message starts with | Meaning | What to do |
|---|---|---|
| `SIGNAL ... published` | A new signal: contract, limit, stop, target, exit time, index level. | If you take it, buy at the limit or better before it ends, place your stop order, report `took`. Otherwise report `skipped`. |
| `EXPIRED` | The limit ended and the system did not count it as bought. | Cancel an unfilled buy order. If yours filled and you had not reported `took`, the system is **not** watching it and `took` is now refused: see "`took` is refused" above. |
| `LIMIT ENDED` | The limit ended; the system counted it as bought. | Cancel an unfilled buy order. If the message asks for a stop order (no exit alert came yet) and you still hold the option, make sure one stop order is waiting, and report `took`. |
| `YOUR LEVELS` | Stop and target from the price you reported. | Set your stop order to that stop. |
| `TARGET reached` | The bid reached the target. | Cancel the stop order, check it shows cancelled, sell. Report `closed`. |
| `STOP reached` | The bid reached the stop. | Check whether your stop order filled. If not and you hold it, cancel it, check, sell. Report `closed`. |
| `INDEX LEVEL broken` | NIFTY passed the level that proves the signal wrong. | Cancel the stop order, check, sell. Report `closed`. |
| `TIME WARNING` (15:00) | Still open. | Close it by 15:10. Keep the stop order until the moment you sell. |
| `TIME EXIT` (15:10) | The exit time has come. | Cancel the stop order, check, sell. Report `closed`. |
| `DATA LOST` | No usable option price for 30 seconds. | **Manage the position yourself** and check your stop order. |
| `DATA BACK` | The price is watched again. Moves in the gap were not seen. | Check the price now. |
| `INDEX DATA LOST` | NIFTY is missing or frozen: the index level is not judged. | Watch NIFTY yourself. Stop and target are still watched. |
| `INDEX DATA BACK` | The index level is watched again. | Check NIFTY now. |
| `Watcher restarted` | `run` started. Nothing was watched while it was down. | Check prices and stop orders for anything listed, and anything you hold that is not listed. |
| `Watching:` (every 15 minutes) | Something is open and the watcher is alive. | **If it stops arriving, the watcher is down**: manage the position yourself. |
| `Kill switch is on` | `stop` was run. | No new signals. What you hold is still yours to close. |
| `KALYX signal wing: test message` | The alert channel was checked: at start, just before a signal, by `test-alert`, or while alerts are not getting through. | Nothing. |
| `(Sent late: made at ...)` | The alert was delayed. | Its prices are old: check the current price before acting. |

After `skipped` or `closed`, no new alert about that signal is made.

### Lines on the console only

| Line | Meaning |
|---|---|
| `no trade: <reason>` | This minute produced no signal. A repeated reason is printed once. |
| `Blocked, do not buy: <reason>` | A signal that was held back. Do not trade it. |
| `!!! ALERT NOT DELIVERED ...` | Your phone did not get that message. Read it on the console. It is tried again. |
| `trying your phone again` | A signal is being re-sent; it is the same signal, not a second one. |
| `alert not sent, out of date` | It was too old to send (a signal after its limit ended). |
| `Not delivered: ...` | Still unsent when `run` ended. It is tried again at the next start in the same mode. |
| `watch failed`, `cycle failed`, `alert sending failed` | Something went wrong in that step. If it repeats, treat open positions as unwatched. |
| `no price step ...` | Your levels use the usual NIFTY option price step of 0.05. |

### Why a signal is blocked

| Reason | Meaning |
|---|---|
| `kill_switch` | `stop` was run (`resume` lifts it). |
| `signal_open` | An earlier published signal is still open in the system's record. Reporting `skipped` or `closed` does not end that record; it ends when the system exits or expires it. |
| `owner_position_open` | You reported `took` and not `closed`. |
| `daily_signal_limit` | 3 signals were published today. |
| `alerts_unavailable` | The test message sent just before publishing did not arrive. |
| `premium_over_limit` | The premium is above `max_premium`. |
| `daily_loss_stop` | The day's loss, or that loss plus this premium, passes `daily_loss_stop`. A skipped signal counts nothing; a bought one that ended without a price counts its full premium. |

Dry runs and hand trading do not block or limit each other (the kill switch stops both). A run watches and alerts
only for its own mode. Whatever an earlier day left open is closed in the record by whichever run starts next.

## Stopping

- `python -m app.signals stop` stops new signals. Open positions are still watched while `run` is going.
- If the command cannot run, create an empty file `data/signals/kill.flag` by hand: it has the same effect, without
  the phone message.
- Ctrl+C in the run window stops everything, **including the watching**.

## Files

Paths are under `backend`.

| Path | What it holds |
|---|---|
| `data/signals/signals.db` (with `-wal` and `-shm` files) | Every decision, signal, report and alert. |
| `data/signals/snapshots.db` | The market snapshots. |
| `data/signals/kill.flag` | Present while the kill switch is on. |
| `data/signals/run.lock` | Present while `run` or `record` works. |
| `data/signals/` (other files) | The cached instrument list. |
| `config/signals.yaml` | Settings; each change gives a new settings version on the records. |
| `config/market_holidays.yaml` | Exchange holidays. |

The `data` folder is not committed to git. Back it up if you want to keep the records, with `run` stopped.
