"""Event-driven backtest of the three strategies on OKX XAU-USDT-SWAP 15m candles.

python backtest.py                    # uses cached data/ (run data.py first or pass --refresh)
python backtest.py --refresh --json ../desk/backtest.json

Execution model (deliberately conservative):
- signal on bar close, fill at next bar open +/- (half spread + slippage)
- stop fills at the stop price minus slippage, or at the open if price gapped through
- if stop and target are both touched inside one bar, the stop is assumed first
- fees charged on notional on both sides; funding ignored (reported separately)
"""
from __future__ import annotations

import argparse
import json
import math
import os
from dataclasses import dataclass

import numpy as np
import pandas as pd

import data as datamod
from risk import RiskConfig, check_entry
from strategies import ALL, BY_NAME, Position, add_indicators, drop_weekends, must_flatten


@dataclass
class CostModel:
    fee_rate: float = 0.0005     # 0.05% taker per side (OKX regular tier; check your own)
    half_spread: float = 0.05    # USD; observed bid/ask 0.1
    slippage: float = 0.05       # USD per side, extra


def run(df: pd.DataFrame, strategies: list, cfg: RiskConfig, cost: CostModel,
        equity0: float = 1000.0) -> dict:
    rows = list(df.itertuples(index=False))
    cash = equity0
    peak = equity0
    positions: dict[str, Position] = {}
    pending_entry: dict[str, object] = {}
    pending_exit: dict[str, str] = {}
    state = {s.name: {} for s in strategies}
    trades, curve = [], []
    cur_day, trades_today, day_start = None, 0, equity0
    adj = cost.half_spread + cost.slippage

    def close(pos: Position, price: float, ts, reason: str):
        nonlocal cash
        gross = pos.side * (price - pos.entry) * pos.size * cfg.ct_val
        fee = price * pos.size * cfg.ct_val * cost.fee_rate
        cash += gross - fee
        pnl = gross - fee - pos.meta["entry_fee"]
        trades.append(dict(strat=pos.strat, side=pos.side, entry_ts=str(pos.entry_ts), exit_ts=str(ts),
                           entry=round(pos.entry, 2), exit=round(price, 2), size=pos.size,
                           pnl=pnl, R=pnl / pos.risk_usd if pos.risk_usd else 0, reason=reason))

    def mtm(price: float) -> float:
        return cash + sum(p.side * (price - p.entry) * p.size * cfg.ct_val for p in positions.values())

    for i in range(1, len(rows)):
        b, prev = rows[i], rows[i - 1]
        if b.date != cur_day:
            cur_day, trades_today, day_start = b.date, 0, mtm(b.open)

        # 1) rule exits decided on previous close -> fill at this open
        for name, why in list(pending_exit.items()):
            pos = positions.pop(name)
            close(pos, b.open - pos.side * adj, b.ts, why)
        pending_exit.clear()

        # 2) entries decided on previous close -> fill at this open
        for name, sig in list(pending_entry.items()):
            px = b.open + sig.side * adj
            if (sig.side > 0 and sig.stop >= px) or (sig.side < 0 and sig.stop <= px):
                continue  # gapped through the stop: skip
            if sig.target is not None and ((sig.side > 0 and sig.target <= px) or (sig.side < 0 and sig.target >= px)):
                continue
            eq = mtm(b.open)
            n, risk_used, _ = check_entry(cfg, sig.side, px, sig.stop, eq, peak,
                                          list(positions.values()), trades_today, day_start)
            if n <= 0:
                continue
            fee = px * n * cfg.ct_val * cost.fee_rate
            cash -= fee
            positions[name] = Position(name, sig.side, px, sig.stop, sig.target, n, i, b.ts,
                                       n * cfg.ct_val * abs(px - sig.stop), extreme=px,
                                       meta={"entry_fee": fee})
            trades_today += 1
        pending_entry.clear()

        # 3) intrabar stops / targets
        for name, pos in list(positions.items()):
            if pos.side > 0:
                hit_stop = b.low <= pos.stop
                hit_tgt = pos.target is not None and b.high >= pos.target
                stop_px = min(b.open, pos.stop) if pos.entry_i < i else pos.stop
            else:
                hit_stop = b.high >= pos.stop
                hit_tgt = pos.target is not None and b.low <= pos.target
                stop_px = max(b.open, pos.stop) if pos.entry_i < i else pos.stop
            if hit_stop:
                positions.pop(name)
                close(pos, stop_px - pos.side * cost.slippage, b.ts, "stop")
            elif hit_tgt:
                positions.pop(name)
                close(pos, pos.target, b.ts, "target")

        # 4) bar close: rule exits + new signals
        eq = mtm(b.close)
        peak = max(peak, eq)
        curve.append((b.ts, eq))
        flat = must_flatten(b.ts)
        for s in strategies:
            pos = positions.get(s.name)
            if pos is not None:
                if flat:
                    pending_exit[s.name] = "weekend"
                elif s.exit(b, pos, i - pos.entry_i):
                    pending_exit[s.name] = "rule"
            elif not flat and i + 1 < len(rows):
                sig = s.entry(b, prev, state[s.name])
                if sig is not None:
                    pending_entry[s.name] = sig

    # close anything left at the last close
    last = rows[-1]
    for pos in list(positions.values()):
        close(pos, last.close - pos.side * adj, last.ts, "end")
    eq_curve = pd.Series([e for _, e in curve], index=pd.DatetimeIndex([t for t, _ in curve]))
    return {"trades": pd.DataFrame(trades), "equity": eq_curve, "equity0": equity0}


def metrics(eq: pd.Series, trades: pd.DataFrame, equity0: float | None = None) -> dict:
    if eq.empty:
        return {}
    daily = eq.resample("1D").last().dropna()
    if equity0 is not None:
        daily = pd.concat([pd.Series([equity0], index=[daily.index[0] - pd.Timedelta(days=1)]), daily])
    rets = daily.pct_change().dropna()
    rets = rets[rets.index.dayofweek < 5]          # trading days only
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    start = equity0 if equity0 is not None else eq.iloc[0]
    total = eq.iloc[-1] / start - 1
    cagr = (eq.iloc[-1] / start) ** (1 / years) - 1 if eq.iloc[-1] > 0 else -1
    dd = (eq / eq.cummax() - 1).min()
    sharpe = rets.mean() / rets.std() * math.sqrt(252) if rets.std() > 0 else 0
    downside = rets[rets < 0].std()
    sortino = rets.mean() / downside * math.sqrt(252) if downside and downside > 0 else 0
    out = dict(total_ret=total, cagr=cagr, max_dd=dd, sharpe=sharpe, sortino=sortino,
               calmar=cagr / abs(dd) if dd < 0 else 0)
    if len(trades):
        w = trades[trades.pnl > 0]
        l = trades[trades.pnl <= 0]
        out.update(trades=len(trades), win_rate=len(w) / len(trades), avg_R=trades.R.mean(),
                   pf=w.pnl.sum() / -l.pnl.sum() if len(l) and l.pnl.sum() < 0 else float("inf"),
                   max_consec_loss=int(max_streak(trades.pnl <= 0)))
    else:
        out.update(trades=0, win_rate=0, avg_R=0, pf=0, max_consec_loss=0)
    return out


def max_streak(mask: pd.Series) -> int:
    best = cur = 0
    for m in mask:
        cur = cur + 1 if m else 0
        best = max(best, cur)
    return best


def split_metrics(res: dict, split_ts: pd.Timestamp) -> tuple[dict, dict]:
    eq, tr = res["equity"], res["trades"]
    ets = pd.to_datetime(tr.entry_ts, utc=True) if len(tr) else pd.Series(dtype="datetime64[ns, UTC]")
    a = metrics(eq[eq.index < split_ts], tr[ets < split_ts] if len(tr) else tr, res["equity0"])
    eq_b = eq[eq.index >= split_ts]
    b = metrics(eq_b, tr[ets >= split_ts] if len(tr) else tr)
    return a, b


def fmt(m: dict) -> str:
    if not m:
        return "-"
    pf = "∞" if m["pf"] == float("inf") else f"{m['pf']:.2f}"
    return (f"{m['trades']:>4} | {m['win_rate']*100:5.1f}% | {m['avg_R']:+.3f} | {pf:>5} | "
            f"{m['total_ret']*100:+7.1f}% | {m['max_dd']*100:6.1f}% | {m['sharpe']:+.2f} | "
            f"{m['calmar']:+.2f} | {m['max_consec_loss']}")


HEAD = "交易數 | 勝率 | 平均R | PF | 總報酬 | 最大回撤 | Sharpe | Calmar | 最長連虧"


def monte_carlo(trades: pd.DataFrame, equity0: float, risk_pct: float, n: int = 2000, seed: int = 7) -> dict:
    """Bootstrap the R-multiples with replacement (fixed-fractional compounding)."""
    if len(trades) < 20:
        return {}
    rng = np.random.default_rng(seed)
    R = trades.R.to_numpy()
    dds, finals = [], []
    for _ in range(n):
        eq = equity0 * np.cumprod(1 + rng.choice(R, size=len(R), replace=True) * risk_pct / 100)
        peak = np.maximum.accumulate(np.concatenate([[equity0], eq]))[1:]
        dds.append((eq / peak - 1).min())
        finals.append(eq[-1] / equity0 - 1)
    return dict(dd_p50=float(np.percentile(dds, 50)), dd_p95=float(np.percentile(dds, 5)),
                ret_p05=float(np.percentile(finals, 5)), ret_p50=float(np.percentile(finals, 50)),
                prob_loss=float(np.mean(np.array(finals) < 0)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inst", default="XAU-USDT-SWAP")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--equity", type=float, default=1000)
    ap.add_argument("--json", default="")
    ap.add_argument("--bar", default="15m", help="15m or 1H (1H is resampled from 15m)")
    ap.add_argument("--no-halt", action="store_true", help="disable the 20%% DD halt to see raw edge")
    args = ap.parse_args()

    raw = datamod.load(args.inst, "15m", refresh=args.refresh)
    raw = drop_weekends(raw)
    if args.bar.upper() == "1H":
        raw = (raw.set_index("ts").resample("1h", label="left", closed="left")
               .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                    close=("close", "last"), vol=("vol", "sum")).dropna().reset_index())
    df = add_indicators(raw)
    df = df.iloc[200:].reset_index(drop=True)            # indicator warm-up
    split = df.ts.iloc[int(len(df) * 0.6)]
    cfg = RiskConfig(dd_halt_pct=1000 if args.no_halt else 20.0)
    print(f"資料：{df.ts.iloc[0]:%Y-%m-%d} → {df.ts.iloc[-1]:%Y-%m-%d}，{len(df)} 根 15m K 線（已去除週末）")
    print(f"樣本內/外切點：{split:%Y-%m-%d}（前 60% / 後 40%，參數未最佳化）\n")

    out = {"bar": args.bar, "halt": not args.no_halt, "generated": pd.Timestamp.now(tz="UTC").isoformat(), "inst": args.inst,
           "range": [str(df.ts.iloc[0]), str(df.ts.iloc[-1])], "split": str(split),
           "equity0": args.equity, "cost_scenarios": {}, "curves": {}}
    scenarios = {"零成本": CostModel(0, 0, 0), "Maker 0.02%": CostModel(0.0002),
                 "Taker 0.05%": CostModel(0.0005), "Taker×2 壓力": CostModel(0.0010, 0.05, 0.15)}
    sets = {s.label: [s] for s in ALL}
    sets["三策略組合"] = ALL
    for cname, cost in scenarios.items():
        print(f"=== 成本情境：{cname} ===\n{'策略':<8} | {HEAD}")
        out["cost_scenarios"][cname] = {}
        for label, strats in sets.items():
            res = run(df, strats, cfg, cost, args.equity)
            m = metrics(res["equity"], res["trades"], args.equity)
            ins, oos = split_metrics(res, split)
            print(f"{label:<8} | {fmt(m)}")
            print(f"{'  樣本內':<8} | {fmt(ins)}")
            print(f"{'  樣本外':<8} | {fmt(oos)}")
            entry = {"all": m, "is": ins, "oos": oos}
            if cname == "Taker 0.05%":
                mc = monte_carlo(res["trades"], args.equity, cfg.risk_pct)
                entry["mc"] = mc
                d = res["equity"].resample("1D").last().dropna()
                out["curves"][label] = [[t.strftime("%Y-%m-%d"), round(v, 2)] for t, v in d.items()]
                if label == "三策略組合" and len(res["trades"]):
                    t = res["trades"]
                    out["recent_trades"] = t.tail(30).round(3).to_dict("records")
                    by = t.groupby("reason").R.agg(["count", "mean"]).round(3)
                    print("  出場原因：", by.to_dict("index"))
                if mc:
                    print(f"  Monte Carlo（R 重抽樣 2000 次）：回撤中位 {mc['dd_p50']*100:.1f}%、"
                          f"95% 最壞 {mc['dd_p95']*100:.1f}%、虧損機率 {mc['prob_loss']*100:.0f}%")
            out["cost_scenarios"][cname][label] = entry
        print()
    if args.json:
        def clean(o):
            if isinstance(o, float):
                return None if (math.isnan(o) or math.isinf(o)) else round(o, 4)
            if isinstance(o, dict):
                return {k: clean(v) for k, v in o.items()}
            if isinstance(o, list):
                return [clean(v) for v in o]
            return o
        with open(args.json, "w") as f:
            json.dump(clean(out), f, ensure_ascii=False, default=str)
        print("寫入", args.json)


if __name__ == "__main__":
    main()
