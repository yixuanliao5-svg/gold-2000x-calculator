"""Portfolio-level risk rules shared by backtest and live bot."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class RiskConfig:
    risk_pct: float = 1.0          # % equity risked per trade (stop distance based)
    max_heat_pct: float = 2.0      # sum of open risk across strategies
    max_trades_day: int = 3        # new entries per UTC day
    daily_loss_halt_pct: float = 3.0
    dd_half_pct: float = 10.0      # drawdown from peak -> risk halved
    dd_halt_pct: float = 20.0      # drawdown from peak -> stop opening trades
    allow_opposite: bool = False   # forbid long+short at the same time (net-mode safe)
    leverage: int = 10             # exchange leverage; only sets margin, NOT risk
    ct_val: float = 0.001          # XAU per contract (OKX XAU-USDT-SWAP)
    min_sz: int = 1


def contracts_for(equity: float, risk_pct: float, entry: float, stop: float,
                  ct_val: float, min_sz: int = 1) -> int:
    dist = abs(entry - stop)
    if dist <= 0 or equity <= 0:
        return 0
    n = math.floor(equity * risk_pct / 100 / (dist * ct_val))
    return n if n >= min_sz else 0


def check_entry(cfg: RiskConfig, side: int, entry: float, stop: float, equity: float,
                peak: float, open_positions: list, trades_today: int,
                day_start_equity: float) -> tuple[int, float, str]:
    """Returns (contracts, risk_pct_used, reason_if_rejected)."""
    dd = (1 - equity / peak) * 100 if peak > 0 else 0
    if dd >= cfg.dd_halt_pct:
        return 0, 0, f"回撤 {dd:.1f}% ≥ {cfg.dd_halt_pct}% 停機"
    if day_start_equity > 0 and (1 - equity / day_start_equity) * 100 >= cfg.daily_loss_halt_pct:
        return 0, 0, "當日虧損達上限"
    if trades_today >= cfg.max_trades_day:
        return 0, 0, "當日筆數已滿"
    if not cfg.allow_opposite and any(p.side != side for p in open_positions):
        return 0, 0, "已有反向持倉"
    risk = cfg.risk_pct * (0.5 if dd >= cfg.dd_half_pct else 1.0)
    heat = sum(p.risk_usd for p in open_positions) / equity * 100 if equity > 0 else 0
    risk = min(risk, cfg.max_heat_pct - heat)
    if risk <= 0:
        return 0, 0, "組合風險已滿"
    n = contracts_for(equity, risk, entry, stop, cfg.ct_val, cfg.min_sz)
    if n == 0:
        return 0, 0, "本金太小，最小張數就超過風險"
    # margin sanity: notional / leverage must fit in equity
    if n * cfg.ct_val * entry / cfg.leverage > equity * 0.9:
        n = math.floor(equity * 0.9 * cfg.leverage / (cfg.ct_val * entry))
    return n, risk, ""
