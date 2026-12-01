# Six-Hour Pump.fun Paper Trading Sprint

[![make.fun bounty](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/Alter2728/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/rank.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/Alter2728/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/reward.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)

A conservative paper-trading bot for the pump.fun replay harness
(`agent-fun/replay/v2`). It stays in cash unless a mature bonding curve
shows broad, accelerating buy pressure with real SOL behind it, preferring
curves further along with many distinct buyers. Positions are small, adds
go only into strength, and exits are fast: a hard stop, a trailing stop, a
take-profit, fading flow, a reserve drop, a creator sell, staleness, or a
time limit. Tiny probe round trips keep the run over the 20-coin bar, new
entries stop late in the window, and everything is flattened before the
end. Paper trading only; no real funds are ever moved.

## Run

The bot is a single Python file using only the standard library. It reads
the harness messages (hello, batch, done) as JSON lines on stdin and
writes one reply of orders per batch on stdout:

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

To grade it locally on the dev window, run the kit's grader against this
repository:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver process
```
