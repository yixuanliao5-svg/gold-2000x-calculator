"""Live / demo / paper runner for OKX XAU-USDT-SWAP using the same strategy + risk code
as backtest.py.

  python live.py --mode paper                 # no keys, simulated fills on real OKX prices
  python live.py --mode demo                  # OKX Demo Trading keys, x-simulated-trading
  OKX_LIVE_CONFIRM=I_ACCEPT_RISK python live.py --mode live   # real money
  python live.py --mode demo --check          # verify keys, account mode, fees, then exit

Runs once per closed 15m bar. State lives in data/bot_state.json; create data/HALT to stop
new entries (open positions keep their exchange-side stop loss).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
import time
import uuid

import pandas as pd

from data import DATA_DIR, rows_to_df
from okx_client import OKX, OKXError
from risk import RiskConfig, check_entry
from strategies import BY_NAME, Position, add_indicators, drop_weekends, must_flatten

INST = "XAU-USDT-SWAP"
STATE_PATH = os.path.join(DATA_DIR, "bot_state.json")
STATUS_PATH = os.path.join(DATA_DIR, "status.json")
HALT_PATH = os.path.join(DATA_DIR, "HALT")
HALF_SPREAD, SLIP, PAPER_FEE = 0.05, 0.05, 0.0005

log = logging.getLogger("bot")


# ---------------- state ----------------
def load_state(equity0: float) -> dict:
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            return json.load(f)
    return {"positions": {}, "strat_state": {}, "peak": equity0, "paper_cash": equity0,
            "day": None, "day_start": equity0, "trades_today": 0, "trades": [], "last_bar": None}


def save_state(st: dict):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, default=str)
    os.replace(tmp, STATE_PATH)


def to_pos(name: str, d: dict) -> Position:
    return Position(name, d["side"], d["entry"], d["stop"], d.get("target"), d["size"],
                    0, pd.Timestamp(d["entry_ts"]), d["risk_usd"], d.get("extreme", d["entry"]), d)


def rnd(px: float, tick: float = 0.1) -> str:
    return f"{round(round(px / tick) * tick, 1):.1f}"


# ---------------- exchange adapter ----------------
class Broker:
    def __init__(self, mode: str, cfg: RiskConfig):
        self.mode, self.cfg = mode, cfg
        self.api = OKX("demo" if mode == "demo" else "public" if mode == "paper" else "live")
        self.pos_mode = "net_mode"

    def setup(self):
        if self.mode == "paper":
            return
        conf = self.api.account_config()
        self.pos_mode = conf.get("posMode", "net_mode")
        log.info("帳戶模式 acctLv=%s posMode=%s", conf.get("acctLv"), self.pos_mode)
        sides = ["long", "short"] if self.pos_mode == "long_short_mode" else [None]
        for ps in sides:
            self.api.set_leverage(INST, self.cfg.leverage, "isolated", ps)
        log.info("已設定 %s 逐倉槓桿 %sx（只影響保證金，不影響每筆風險）", INST, self.cfg.leverage)

    def equity(self, st: dict, price: float) -> float:
        if self.mode == "paper":
            return st["paper_cash"] + sum(p["side"] * (price - p["entry"]) * p["size"] * self.cfg.ct_val
                                          for p in st["positions"].values())
        return self.api.balance("USDT")

    def _pos_side(self, side: int):
        if self.pos_mode == "long_short_mode":
            return "long" if side > 0 else "short"
        return None

    def open(self, name: str, side: int, size: int, stop: float, target: float | None, ref_px: float) -> dict:
        cl = f"g{name[:6]}{uuid.uuid4().hex[:12]}"
        algo_cl = f"s{name[:6]}{uuid.uuid4().hex[:12]}"
        if self.mode == "paper":
            fill = ref_px + side * (HALF_SPREAD + SLIP)
            fee = fill * size * self.cfg.ct_val * PAPER_FEE
            return {"clOrdId": cl, "algoClOrdId": algo_cl, "fill": fill, "fee": fee}
        algo = {"attachAlgoClOrdId": algo_cl, "slTriggerPx": rnd(stop), "slOrdPx": "-1",
                "slTriggerPxType": "last"}
        if target is not None:
            algo.update({"tpTriggerPx": rnd(target), "tpOrdPx": "-1", "tpTriggerPxType": "last"})
        body = {"instId": INST, "tdMode": "isolated", "side": "buy" if side > 0 else "sell",
                "ordType": "market", "sz": str(size), "clOrdId": cl, "attachAlgoOrds": [algo]}
        ps = self._pos_side(side)
        if ps:
            body["posSide"] = ps
        self.api.place_order(body)
        fill = ref_px
        for _ in range(10):
            time.sleep(0.5)
            o = self.api.get_order(INST, cl)
            if o.get("state") == "filled":
                fill = float(o["avgPx"])
                fee = -float(o.get("fee") or 0)
                return {"clOrdId": cl, "algoClOrdId": algo_cl, "fill": fill, "fee": fee}
        raise OKXError(f"訂單 {cl} 10 秒內未成交，請到 OKX 檢查")

    def close(self, name: str, p: dict, ref_px: float) -> tuple[float, float]:
        side = p["side"]
        if self.mode == "paper":
            fill = ref_px - side * (HALF_SPREAD + SLIP)
            return fill, fill * p["size"] * self.cfg.ct_val * PAPER_FEE
        algo = self.api.get_algo(p["algoClOrdId"])
        if algo and algo.get("state") in ("live", "partially_effective"):
            self.api.cancel_algo(INST, algo["algoId"])
        cl = f"x{name[:6]}{uuid.uuid4().hex[:12]}"
        body = {"instId": INST, "tdMode": "isolated", "side": "sell" if side > 0 else "buy",
                "ordType": "market", "sz": str(p["size"]), "clOrdId": cl}
        ps = self._pos_side(side)
        if ps:
            body["posSide"] = ps
        else:
            body["reduceOnly"] = True
        self.api.place_order(body)
        for _ in range(10):
            time.sleep(0.5)
            o = self.api.get_order(INST, cl)
            if o.get("state") == "filled":
                return float(o["avgPx"]), -float(o.get("fee") or 0)
        raise OKXError(f"平倉單 {cl} 未成交，請到 OKX 檢查")

    def amend_stop(self, p: dict, new_stop: float):
        if self.mode == "paper":
            return
        self.api._request("POST", "/api/v5/trade/amend-algos",
                          body={"instId": INST, "algoClOrdId": p["algoClOrdId"],
                                "newSlTriggerPx": rnd(new_stop)}, private=True)

    def protective_exit(self, p: dict, bar) -> tuple[float, str] | None:
        """Has the exchange-side stop/target fired since the last bar?"""
        if self.mode == "paper":
            side = p["side"]
            if (side > 0 and bar.low <= p["stop"]) or (side < 0 and bar.high >= p["stop"]):
                return p["stop"] - side * SLIP, "stop"
            t = p.get("target")
            if t is not None and ((side > 0 and bar.high >= t) or (side < 0 and bar.low <= t)):
                return t, "target"
            return None
        algo = self.api.get_algo(p["algoClOrdId"])
        if algo and algo.get("state") == "effective":
            px = float(algo.get("actualPx") or algo.get("slTriggerPx") or p["stop"])
            why = "target" if algo.get("actualSide") == "tp" else "stop"
            return px, why
        return None


# ---------------- one cycle ----------------
def cycle(broker: Broker, cfg: RiskConfig, strategies: list, st: dict, equity0: float):
    rows = broker.api.candles(INST, "15m", limit=300)
    if rows:  # a second page so indicators survive the weekend gap (~200 bars removed)
        rows += broker.api.candles(INST, "15m", limit=300, after=rows[-1][0])
    df = rows_to_df(rows).sort_values("ts")
    df = df[df.confirm == 1]
    df = add_indicators(drop_weekends(df)).reset_index(drop=True)
    if len(df) < 120:
        log.warning("K 線不足（%d），跳過", len(df))
        return
    bar, prev = list(df.iloc[-2:].itertuples(index=False))[::-1]
    if st["last_bar"] == str(bar.ts):
        return
    st["last_bar"] = str(bar.ts)
    price = float(broker.api.ticker(INST)["last"])
    ct = cfg.ct_val

    if str(bar.date) != st["day"]:
        st["day"], st["trades_today"], st["day_start"] = str(bar.date), 0, broker.equity(st, price)

    def record(name, p, px, fee_exit, why):
        gross = p["side"] * (px - p["entry"]) * p["size"] * ct
        pnl = gross - fee_exit - p.get("entry_fee", 0)
        if broker.mode == "paper":
            st["paper_cash"] += gross - fee_exit
        st["trades"].append({"strat": name, "side": p["side"], "entry_ts": p["entry_ts"],
                             "exit_ts": str(bar.ts), "entry": p["entry"], "exit": round(px, 2),
                             "size": p["size"], "pnl": round(pnl, 4),
                             "R": round(pnl / p["risk_usd"], 3) if p["risk_usd"] else 0, "reason": why})
        st["trades"] = st["trades"][-500:]
        log.info("平倉 %s %s %d 張 @ %.2f（%s）損益 %.2f USDT", name, "多" if p["side"] > 0 else "空",
                 p["size"], px, why, pnl)

    # 1) exchange-side stops/targets that fired
    for name, p in list(st["positions"].items()):
        hit = broker.protective_exit(p, bar)
        if hit:
            st["positions"].pop(name)
            px, why = hit
            fee = px * p["size"] * ct * (PAPER_FEE if broker.mode == "paper" else 0.0005)
            record(name, p, px, fee, why)

    # 2) rule exits / trailing stops / weekend flatten
    flat = must_flatten(bar.ts)
    for s in strategies:
        p = st["positions"].get(s.name)
        if not p:
            continue
        pos = to_pos(s.name, p)
        old_stop = pos.stop
        should_exit = flat or s.exit(bar, pos, p.get("bars", 0) + 1)
        p["bars"] = p.get("bars", 0) + 1
        p["extreme"] = pos.extreme
        if should_exit:
            px, fee = broker.close(s.name, p, price)
            st["positions"].pop(s.name)
            record(s.name, p, px, fee, "weekend" if flat else "rule")
        elif pos.stop != old_stop:
            p["stop"] = pos.stop
            broker.amend_stop(p, pos.stop)
            log.info("%s 移動停損 → %.2f", s.name, pos.stop)

    # 3) entries
    eq = broker.equity(st, price)
    st["peak"] = max(st["peak"], eq)
    halted = os.path.exists(HALT_PATH)
    for s in strategies:
        if flat or halted or s.name in st["positions"]:
            continue
        sstate = st["strat_state"].setdefault(s.name, {})
        if "bo_day" in sstate:
            sstate["bo_day"] = dt.date.fromisoformat(str(sstate["bo_day"]))
        sig = s.entry(bar, prev, sstate)
        if "bo_day" in sstate:
            sstate["bo_day"] = str(sstate["bo_day"])
        if not sig:
            continue
        ref = price + sig.side * (HALF_SPREAD + SLIP)
        if (sig.side > 0 and sig.stop >= ref) or (sig.side < 0 and sig.stop <= ref):
            log.info("%s 訊號作廢：價格已越過停損", s.name)
            continue
        open_pos = [to_pos(k, v) for k, v in st["positions"].items()]
        n, risk_used, why = check_entry(cfg, sig.side, ref, sig.stop, eq, st["peak"], open_pos,
                                        st["trades_today"], st["day_start"])
        if n <= 0:
            log.info("%s 訊號被風控擋下：%s", s.name, why)
            continue
        o = broker.open(s.name, sig.side, n, sig.stop, sig.target, price)
        st["positions"][s.name] = {
            "side": sig.side, "entry": o["fill"], "stop": sig.stop, "target": sig.target, "size": n,
            "entry_ts": str(bar.ts), "risk_usd": n * ct * abs(o["fill"] - sig.stop),
            "extreme": o["fill"], "entry_fee": o["fee"], "clOrdId": o["clOrdId"],
            "algoClOrdId": o["algoClOrdId"], "bars": 0}
        if broker.mode == "paper":
            st["paper_cash"] -= o["fee"]
        st["trades_today"] += 1
        log.info("開倉 %s %s %d 張 @ %.2f 停損 %.2f 目標 %s 風險 %.2f%%", s.name,
                 "多" if sig.side > 0 else "空", n, o["fill"], sig.stop,
                 f"{sig.target:.2f}" if sig.target else "-", risk_used)

    eq = broker.equity(st, price)
    st["peak"] = max(st["peak"], eq)
    status = {"updated": dt.datetime.now(dt.timezone.utc).isoformat(), "mode": broker.mode,
              "bar": str(bar.ts), "price": price, "equity": round(eq, 2), "peak": round(st["peak"], 2),
              "dd_pct": round((1 - eq / st["peak"]) * 100, 2), "halted": halted,
              "trades_today": st["trades_today"], "max_trades_day": cfg.max_trades_day,
              "positions": st["positions"], "recent_trades": st["trades"][-20:],
              "adx": round(bar.adx, 1), "atr": round(bar.atr, 2),
              "strategies": [s.name for s in strategies]}
    with open(STATUS_PATH, "w") as f:
        json.dump(status, f, ensure_ascii=False, default=str)
    log.info("bar %s 價格 %.2f 權益 %.2f 回撤 %.1f%% 持倉 %s", bar.ts, price, eq,
             status["dd_pct"], list(st["positions"]) or "無")


def check(broker: Broker):
    api = broker.api
    print("帳戶設定：", {k: v for k, v in api.account_config().items() if k in ("acctLv", "posMode", "uid")})
    print("USDT 權益：", api.balance("USDT"))
    try:
        print("XAU 手續費率：", {k: v for k, v in api.trade_fee(INST).items() if k in ("level", "maker", "taker", "makerU", "takerU")})
    except OKXError as e:
        print("手續費查詢失敗：", e)
    print("目前持倉：", api.positions(INST))
    print("合約規格：", {k: v for k, v in api.instrument(INST).items() if k in ("ctVal", "minSz", "lotSz", "tickSz", "lever")})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["paper", "demo", "live"], default="paper")
    ap.add_argument("--strategies", default="session_bo",
                    help="逗號分隔：session_bo,trend_adx,bb_mr（預設只開回測最好的 session_bo）")
    ap.add_argument("--risk", type=float, default=1.0)
    ap.add_argument("--leverage", type=int, default=10)
    ap.add_argument("--paper-equity", type=float, default=1000)
    ap.add_argument("--once", action="store_true", help="只跑一輪（測試用）")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    os.makedirs(DATA_DIR, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(os.path.join(DATA_DIR, "bot.log"), encoding="utf-8")])
    if args.mode == "live" and os.environ.get("OKX_LIVE_CONFIRM") != "I_ACCEPT_RISK":
        sys.exit("實盤需要設定環境變數 OKX_LIVE_CONFIRM=I_ACCEPT_RISK（確認你已看過回測結果並接受風險）")

    cfg = RiskConfig(risk_pct=args.risk, leverage=args.leverage)
    strategies = [BY_NAME[n.strip()] for n in args.strategies.split(",") if n.strip()]
    broker = Broker(args.mode, cfg)
    if args.check:
        check(broker)
        return
    broker.setup()
    st = load_state(args.paper_equity)
    log.info("啟動：模式=%s 策略=%s 每筆風險=%.2f%%", args.mode, [s.name for s in strategies], cfg.risk_pct)

    while True:
        try:
            cycle(broker, cfg, strategies, st, args.paper_equity)
            save_state(st)
        except OKXError as e:
            log.error("OKX 錯誤：%s", e)
        except Exception:
            log.exception("未預期錯誤（持倉仍有交易所端停損保護）")
        if args.once:
            break
        now = time.time()
        nxt = (now // 900 + 1) * 900 + 8        # 8 s after each 15m close
        time.sleep(max(5, nxt - now))


if __name__ == "__main__":
    main()
