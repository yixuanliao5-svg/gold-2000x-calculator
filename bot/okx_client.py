"""OKX v5 REST client (only the endpoints this bot needs).

Public endpoints need no keys. Private endpoints read keys from environment
variables; keys are never written to disk or logged.

Modes:
  demo  -> sends header x-simulated-trading: 1 (needs keys created in OKX Demo Trading)
  live  -> real money
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import time

import requests

BASE = "https://www.okx.com"


class OKXError(RuntimeError):
    pass


class OKX:
    def __init__(self, mode: str = "public", timeout: float = 15.0):
        self.mode = mode
        self.timeout = timeout
        self.s = requests.Session()
        self.key = os.environ.get("OKX_API_KEY", "")
        self.secret = os.environ.get("OKX_API_SECRET", "")
        self.passphrase = os.environ.get("OKX_API_PASSPHRASE", "")

    # ---------- low level ----------
    def _sign(self, ts: str, method: str, path: str, body: str) -> str:
        msg = f"{ts}{method}{path}{body}".encode()
        return base64.b64encode(hmac.new(self.secret.encode(), msg, hashlib.sha256).digest()).decode()

    def _request(self, method: str, path: str, params: dict | None = None,
                 body: dict | list | None = None, private: bool = False, retries: int = 3):
        if params:
            q = "&".join(f"{k}={v}" for k, v in params.items() if v is not None and v != "")
            path = f"{path}?{q}" if q else path
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        last = None
        for attempt in range(retries):
            headers = {"Content-Type": "application/json"}
            if private:
                if not (self.key and self.secret and self.passphrase):
                    raise OKXError("缺少 OKX_API_KEY / OKX_API_SECRET / OKX_API_PASSPHRASE 環境變數")
                ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                headers.update({
                    "OK-ACCESS-KEY": self.key,
                    "OK-ACCESS-SIGN": self._sign(ts, method, path, payload),
                    "OK-ACCESS-TIMESTAMP": ts,
                    "OK-ACCESS-PASSPHRASE": self.passphrase,
                })
            if self.mode == "demo":
                headers["x-simulated-trading"] = "1"
            try:
                r = self.s.request(method, BASE + path, data=payload or None,
                                   headers=headers, timeout=self.timeout)
                if r.status_code == 429:
                    time.sleep(1 + attempt)
                    continue
                j = r.json()
            except (requests.RequestException, ValueError) as e:
                last = e
                time.sleep(1.5 * (attempt + 1))
                continue
            if j.get("code") != "0":
                # surface per-order error messages too
                detail = j.get("data") or ""
                raise OKXError(f"OKX {path} code={j.get('code')} msg={j.get('msg')} data={detail}")
            return j["data"]
        raise OKXError(f"OKX request failed after {retries} tries: {last}")

    # ---------- public ----------
    def instrument(self, inst_id: str) -> dict:
        inst_type = "SWAP" if inst_id.endswith("SWAP") else "SPOT"
        return self._request("GET", "/api/v5/public/instruments",
                             {"instType": inst_type, "instId": inst_id})[0]

    def ticker(self, inst_id: str) -> dict:
        return self._request("GET", "/api/v5/market/ticker", {"instId": inst_id})[0]

    def candles(self, inst_id: str, bar: str = "15m", limit: int = 300, after: str | None = None,
                history: bool = False) -> list:
        """Newest first. Each row: ts,o,h,l,c,vol,volCcy,volCcyQuote,confirm"""
        path = "/api/v5/market/history-candles" if history else "/api/v5/market/candles"
        return self._request("GET", path, {"instId": inst_id, "bar": bar,
                                           "limit": min(limit, 100 if history else 300),
                                           "after": after})

    def funding_rate(self, inst_id: str) -> dict:
        return self._request("GET", "/api/v5/public/funding-rate", {"instId": inst_id})[0]

    # ---------- private ----------
    def account_config(self) -> dict:
        return self._request("GET", "/api/v5/account/config", private=True)[0]

    def balance(self, ccy: str = "USDT") -> float:
        d = self._request("GET", "/api/v5/account/balance", {"ccy": ccy}, private=True)[0]
        for item in d.get("details", []):
            if item.get("ccy") == ccy:
                return float(item.get("eq") or 0)
        return 0.0

    def trade_fee(self, inst_id: str) -> dict:
        return self._request("GET", "/api/v5/account/trade-fee",
                             {"instType": "SWAP", "instFamily": inst_id.replace("-SWAP", "")},
                             private=True)[0]

    def positions(self, inst_id: str) -> list:
        return self._request("GET", "/api/v5/account/positions", {"instId": inst_id}, private=True)

    def set_leverage(self, inst_id: str, lever: int, mgn_mode: str, pos_side: str | None = None):
        body = {"instId": inst_id, "lever": str(lever), "mgnMode": mgn_mode}
        if pos_side:
            body["posSide"] = pos_side
        return self._request("POST", "/api/v5/account/set-leverage", body=body, private=True)

    def place_order(self, body: dict) -> dict:
        return self._request("POST", "/api/v5/trade/order", body=body, private=True)[0]

    def get_order(self, inst_id: str, cl_ord_id: str) -> dict:
        return self._request("GET", "/api/v5/trade/order",
                             {"instId": inst_id, "clOrdId": cl_ord_id}, private=True)[0]

    def get_algo(self, algo_cl_ord_id: str) -> dict | None:
        try:
            d = self._request("GET", "/api/v5/trade/order-algo",
                              {"algoClOrdId": algo_cl_ord_id}, private=True)
            return d[0] if d else None
        except OKXError:
            return None

    def cancel_algo(self, inst_id: str, algo_id: str):
        return self._request("POST", "/api/v5/trade/cancel-algos",
                             body=[{"instId": inst_id, "algoId": algo_id}], private=True)
