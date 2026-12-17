# Project Rules: NBA Odds & EV Research WebApp

## 1. Architecture & Zero-Cost Constraints
- **Zero-Cost Stack**: GitHub Public Repo + GitHub Actions + Python + Firebase Hosting (Pure Static JSON).
- **Zero-Cost Firebase**: 嚴禁引入 Cloud Functions 或高頻 Firestore/RTDB 讀寫；所有前後端資料交換以靜態 JSON 為主。

## 2. Directory Structure
```text
Basketball/
├── .antigravityignore          # 屏蔽 data/snapshots/、public/data/*.json、.venv/、__pycache__/
├── .gitignore                  # 公開 Repo 安全防護：屏蔽 .env、.venv/、__pycache__/、.firebase/、*.log
├── GEMINI.md                   # 專案架構與開發規範
├── requirements.txt            # Python 依賴套件（精簡輕量）
├── config/
│   └── nba_teams.json          # NBA 30 隊跨平台標準化對照表（espn_id、縮寫、全名、Polymarket/Kalshi 關鍵字）
├── src/
│   ├── fetchers/
│   │   ├── espn.py             # 核心：抓 ESPN 公開 API（今日賽程、盤口、單場 summary 傷兵）
│   │   ├── polymarket.py       # 零水基準：抓 Polymarket Gamma API 的 NBA 活躍賽事價格與成交量
│   │   ├── kalshi.py           # 零水基準：抓 Kalshi 公開端點的 NBA 市場價格
│   │   └── odds_scraper.py     # 輔助比價：公開比分網多莊盤口爬蟲（加 timeout 與失敗回退，絕不阻斷流程）
│   ├── engine/
│   │   ├── devig.py            # Phase 2 實作：賠率去水與隱含機率
│   │   ├── model.py            # Phase 2 實作：預測與 EV 計算
│   │   └── backtest.py         # Phase 2 實作：歷史回測與 CLV 驗證
│   └── build_snapshot.py       # 整合三源資料，用 nba_teams.json 對齊並輸出壓縮後的 public/data/today.json
├── data/
│   └── snapshots/              # 供未來存歷史盤口快照算變盤與 CLV
└── public/
    └── data/                   # 輸出今日 JSON
```

## 3. Quota & Token Discipline
- **Surgical Edits Only**: 只修改或輸出有變動的函式與區塊，嚴禁重寫整個未受影響的檔案。
- **No Blind Scanning**: 未經明確要求，禁止遍歷整個目錄或讀取未點名的檔案。
- **Concise Output**: 省略寒暄、背景重述與冗長解釋。直接列出：1) 修改檔案與重點 2) 驗證指令。
- **Fail Fast**: 執行指令或測試出錯時，先分析 Traceback 定位根因，禁止連續盲試超過 2 次。
- **Agent Terminal Execution**: 後續所有 PowerShell、Python、Git 與測試指令，一律由 Antigravity 直接在終端機執行並回報結果，不要求使用者手動貼上執行。

## 4. Engineering & Quantitative Standards
- **No Mock Data in Logic**: 禁止用寫死的假數據（Mock）掩蓋爬蟲或計算失敗；抓不到資料須明確拋出警告並使用安全的空結構或回退值（Graceful Fallback）。
- **Strict Anti-Leakage**: 所有時間序列與特徵計算（滾動平均、Elo、評分）必須使用 `.shift(1)` 或嚴格早於比賽日期的切片，嚴禁未來資訊洩漏。
- **De-vig & EV Verification**: 任何賠率去水與 EV 計算模組必須附帶 `pytest` 邊界單元測試（含無效賠率與負 EV 情境）。
