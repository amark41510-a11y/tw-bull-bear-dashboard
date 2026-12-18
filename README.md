# 台股多空儀表板

每天台灣時間 08:00 由 GitHub Actions 抓取國發會「景氣對策信號」與「台灣製造業 PMI」，
計算多空分數後寫入 `docs/data.json`，網頁 `docs/index.html` 由 GitHub Pages 提供。

- 本機試跑：`python scripts/build_data.py docs/data.json`，再 `cd docs && python -m http.server` 開 http://localhost:8000
- 規則與資料來源見 `scripts/build_data.py` 開頭說明。
- GitHub Pages 設定：Settings → Pages → Source 選 `main` 分支的 `/docs` 資料夾。
