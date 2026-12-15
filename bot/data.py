"""Download and cache OKX candles to data/<inst>_<bar>.csv (UTC timestamps)."""
from __future__ import annotations

import os
import sys
import time

import pandas as pd

from okx_client import OKX

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
COLS = ["ts", "open", "high", "low", "close", "vol", "volCcy", "volCcyQuote", "confirm"]


def rows_to_df(rows: list) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=COLS)
    df["ts"] = pd.to_datetime(df["ts"].astype("int64"), unit="ms", utc=True)
    for c in ["open", "high", "low", "close", "vol"]:
        df[c] = df[c].astype(float)
    df["confirm"] = df["confirm"].astype(int)
    return df[["ts", "open", "high", "low", "close", "vol", "confirm"]]


def fetch_history(inst: str, bar: str = "15m", start: pd.Timestamp | None = None,
                  client: OKX | None = None, verbose: bool = True) -> pd.DataFrame:
    """Walk backwards from now until `start` (or the listing date)."""
    client = client or OKX()
    out, after = [], None
    while True:
        rows = client.candles(inst, bar, limit=100, after=after, history=True)
        if not rows:
            break
        out.extend(rows)
        after = rows[-1][0]
        oldest = pd.to_datetime(int(after), unit="ms", utc=True)
        if verbose and len(out) % 2000 == 0:
            print(f"  {len(out)} bars, back to {oldest:%Y-%m-%d}", file=sys.stderr)
        if start is not None and oldest <= start:
            break
        time.sleep(0.11)  # history-candles: 20 req / 2 s
    df = rows_to_df(out) if out else pd.DataFrame(columns=["ts", "open", "high", "low", "close", "vol", "confirm"])
    return df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def load(inst: str = "XAU-USDT-SWAP", bar: str = "15m", refresh: bool = True) -> pd.DataFrame:
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, f"{inst}_{bar}.csv")
    cached = None
    if os.path.exists(path):
        cached = pd.read_csv(path, parse_dates=["ts"])
        cached["ts"] = pd.to_datetime(cached["ts"], utc=True)
    if refresh:
        start = cached["ts"].max() if cached is not None and len(cached) else None
        new = fetch_history(inst, bar, start=start)
        df = pd.concat([cached, new]) if cached is not None else new
        df = df.drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)
        df = df[df["confirm"] == 1].reset_index(drop=True)  # only closed bars
        df.to_csv(path, index=False)
        return df
    if cached is None:
        raise FileNotFoundError(path)
    return cached


if __name__ == "__main__":
    d = load(*(sys.argv[1:3] or []))
    print(f"{len(d)} bars  {d.ts.iloc[0]} -> {d.ts.iloc[-1]}")
