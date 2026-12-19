# 專案記憶：TradingView 指標 / 策略開發

## 使用者背景
- 主要商品：XAUUSD（Bybit XAUUSD.s），1 手 = 100 盎司，槓桿 1:2000
- 本金約 $100，每筆風險目標 2%；偏好被動執行、回撤 < 20%
- 用繁體中文溝通；喜歡「一看就懂」的圖面（色框、標籤、表格），常傳 IG / TradingView 截圖要求仿做
- 偏好順勢；對 SMC / ICT 概念（AMD、CRT、掃流動性、FVG、OB、OTE）有興趣

## 寫 Pine 的固定規則（自己的標準）
1. `//@version=6`，所有訊號只在 `barstate.isconfirmed` 判斷；大週期用 `request.security(..., expr[1], lookahead=barmerge.lookahead_on)` → 不重繪
2. 下一根開盤進場；指標版同一根同時碰到止損和止盈 → 算止損（保守、會低估）；`strategy()` 宣告一律加 `use_bar_magnifier=true`（K 線放大鏡，需 Premium）
3. 距離參數用 ATR 倍數，不寫死美元；成本用點差或「價格 %」
4. 一律附統計表：筆數、勝率 vs 隨機基準、★ 平均每筆 R（含成本）、獲利因子、最大回撤
5. 新條件先做成「關閉 / 標示 / 必要」三段，統計表分開算 ✓ / ✗ 的平均 R，用數據決定留不留
6. 不寫死任何人的 webhook / PineConnector ID；警報用 `alert.freq_once_per_bar_close`
7. 不宣稱會賺錢；每支都註明「未在 TradingView 編譯、參數未驗證」直到使用者回報

## 向「1M2PERCENT MACD DCA/TP/SL」教學策略學到的寫法（使用者要求記住）
值得學：
- **直接寫成 `strategy()`**：在宣告就設 `commission_type / commission_value / slippage`，用 TradingView 策略測試器出正式報告，而不是只在指標裡自己算
- **輸入介面**：每個參數都有中文標題 + `tooltip` 說明「勾選時 / 取消時會怎樣」；用 `group` 分區、`inline` 把「開關 + 數值」排同一行（例：☑ 啟用停利｜高於成本 X%）
- **功能都做成開關**：分批（DCA）、冷卻、停利、停損各自可關，方便 A/B 比較
- **加碼冷卻**：買進後要等指標先「重置」（例：MACD 快線回到 0 以上）才允許下一次加碼，避免同一段下跌連續接刀
- **安全下單數量**：權益取 `math.max(strategy.equity, 0)`；用 `syminfo.pointvalue` 換算合約價值；期貨取整數口；資金不足最小單位時可選擇補齊最小單位
- **圖面輔助線**：持倉時畫「平均成本線、目標價線、停損線」（`plot.style_linebr`）
- 出場後把狀態變數（已買份數、冷卻旗標）全部重置

要避免（它的弱點）：
- 攤平 + 預設不止損 → 高勝率、負偏態，長空頭會深套；任何策略的整體部位止損預設要開
- 冷卻門檻用價格單位（MACD 值），換商品要重調 → 改用標準化（例：柱狀體 / ATR）
- 只看收盤觸發停利，成交在下一根開盤，報告要標明

## 檔案位置
- `index.html`：黃金 2000x 手數試算器
- `tradingview/*.pine`：各指標，說明在 `tradingview/README.md`
- PR #2（分支 `claude/gallant-fermat-by3i3o`）收錄所有 Pine 腳本
