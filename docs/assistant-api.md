# AI 助理用的入口（SP-2859）

站主自己的 AI 助理（另一個程式）從這裡讀課表與同步狀態、替站主回答等同意的課表改動、新增或改賽事。跟 Debug API（`docs/debug-api.md`，給寫程式的 agent 查問題用）是兩回事：這裡的欄位固定、內容少，金鑰只開這幾條路。

- 程式：`backend/api/assistant.py`（端點）、`backend/assistant_auth.py`（金鑰、流量限制、紀錄）、`backend/tenancy_mw.py`（登入模式放行、擋其他路徑）
- 設定頁：設定 › 進階設定 › **AI 助理的金鑰**（`backend/static/assistant_api.js`）
- 測試：`backend/tests/test_assistant_api_sp2859.py`、`backend/tests/e2e/test_assistant_key_sp2859_e2e.py`

## 金鑰

| | 讀取金鑰 | 寫入金鑰 |
|---|---|---|
| 開頭 | `trcar_` | `trcaw_` |
| 能做 | 下面的 GET | 下面的 POST／PATCH |
| 用錯 | 拿去寫 → 403 `SCOPE` | 拿去讀 → 403 `SCOPE` |

- 只有站主能在設定頁產生；每種同時只有一把有效，「換一把」時舊的馬上失效；沒有到期日，不用了就撤銷。
- 只在產生時顯示一次，資料庫 `assistant_keys` 只存 SHA-256。
- 標頭 `X-TRC-Assistant-Token: <金鑰>`，或 `Authorization: Bearer <金鑰>`。前面有密碼代理時 `Authorization` 會被代理用掉，要用前者。不收網址參數，也不看 cookie。
- **金鑰只開 `/api/assistant/`**：帶著它打任何其他路徑一律 403 `ASSISTANT_KEY_ONLY`，就算同一個請求還有登入的 cookie。
- 每把每分鐘 60 次；同一個 IP 10 分鐘內認證失敗超過 10 次，接下來 10 分鐘的錯誤金鑰都回 429。
- 每次用寫入金鑰做事（包括被擋下來的）記一筆在 `assistant_log`，設定頁看得到最近 10 筆，資料庫留最新 500 筆。

## 共通

- 回應是 JSON，都有 `format: 1`。沒有的數字是 `null`，清單是 `[]`，不會用 0 代替。數字沒有特別註明就沒有先取整。
- 沒有 GPS、檔名、帳號、密碼；睡眠與恢復不提供。
- 讀的端點不改課表、不起同步、不重排。
- 錯誤：`{"detail": {"code": "…", "message": "…"}}`。

| 狀態 | code | 意思 |
|---|---|---|
| 400 | `BAD_REQUEST`、`MULTI_DAY` | 參數不對；多日行程不能從這裡改距離、爬升 |
| 401 | `TOKEN_MISSING`、`TOKEN_INVALID`、`TOKEN_REVOKED` | 沒帶金鑰、不認得、已撤銷 |
| 403 | `SCOPE`、`DELETE_NOT_ALLOWED`、`ASSISTANT_KEY_ONLY` | 用錯把；不能刪賽事；這條路不給金鑰用 |
| 404 | `NOT_FOUND` | 沒有這場賽事 |
| 409 | `EXISTS` | 同名、同一天的賽事已經有了（`id` 是那一場） |
| 429 | `RATE_LIMITED`、`BLOCKED` | 太頻繁（看 `Retry-After`） |
| 503 | `NOT_READY`、`BUSY` | 資料還在整理、同時太多請求；等 `Retry-After` 秒再試 |

## 讀

### `GET /api/assistant/day?date=YYYY-MM-DD`（不給就是今天）

```json
{"format": 1, "date": "2026-10-02",
 "plan": [{"uid": "…", "title": "輕鬆跑", "type": "easy", "distance_km": null, "duration_min": 30,
           "elevation_m": null, "target": null, "note": "依最新的活動重新排課；原本 45 分鐘",
           "state": "active", "status": null}],
 "sleep": null, "recovery": null,
 "week": {"start": "2026-09-28", "mode": "base", "mode_label": "基礎期", "why": []},
 "synced_at": "2026-10-02T06:10:00"}
```

- 內容是課表頁那一天現在會顯示的課（還沒打開過課表頁也一樣）；沒課是空清單。
- `type`：`easy`、`long`、`tempo`、`interval`、`hill`、`strength`、`race`、`heat`（被動熱適應）。
- `note`：為什麼跟原本排的不一樣（自動調整的原因、原本的日期／分鐘／課名）、課本身的備註、那一週是減量或恢復週、這堂有改動在等同意。都沒有是 `null`。
- `status`：`done`、`partial`、`off_plan`、`missed`、`open`（過了還沒配對），今天以後是 `null`。

### `GET /api/assistant/activities?days=14`（1–90）

`activities`：新的在前，每筆 `date`、`start`、`title`（自己取的名稱，沒有就用課型）、`type`、`category`、`distance_km`、`duration_min`、`elevation_m`、`avg_hr`。已排除的壞檔不列。

### `GET /api/assistant/sync`

| 欄位 | 意思 |
|---|---|
| `source`、`source_name`、`enabled` | 資料來源、自動同步有沒有開 |
| `login` | 登入檢查的結果（跟總覽頁的橫幅同一個，5 分鐘內不重查） |
| `problem`、`problem_text` | `expired` 登入過期、`logged_out` 沒登入、`failed` 上次同步失敗、`null` 沒問題；後者是一句話 |
| `expired` | 過期的登入 `[{name, needs: ["sync"｜"push"], message}]` |
| `last_ok_at`、`last_run` | 上次成功的時間、上次執行的結果 |
| `last_activity` | 最近一筆活動 `{date, start, category}` |
| `push` | `{provider, provider_label, auto_push, from, to, not_on_watch: [{date, title, status, reason}]}`；`status` 是 `failed` 推失敗、`not_pushed` 還沒推、`outdated` 手錶上是舊版。課表算不出來時整個是 `null` |

### `GET /api/assistant/changes?limit=10`（1–50）

`auto`（自動調整有沒有開）、`asks`（`risky` 只問有風險的、`all` 大改動都問、`off` 都不問）、`pending`（等同意的一筆或 `null`）、`recent`（其他的，新的在前）。每筆：

```json
{"id": 12, "at": "2026-10-02T06:10:00Z", "status": "pending", "summary": "調整 1 堂（待你確認）",
 "why_ask": [{"text": "…", "date": null, "uid": null}],
 "items": [{"uid": "…", "action": "changed", "date": "2026-10-02", "title": "輕鬆跑", "minutes": 120,
            "reason": "依最新的活動重新排課", "before": {"minutes": 45}}],
 "can_undo": false, "push": null}
```

### `GET /api/assistant/season`

`today`、`phase`（`kind, label, goal, start, end, why` 或 `null`）、`events`（還沒過的賽事，近的在前）：`id, name, date, end, days, kind, kind_label, priority, distance_km, climbing_m, days_to`，加上 `feasibility`（`level, label, advice`）、`readiness`（`level, label, checks`）、`readiness_text`（下一場 A 賽事的賽前準備那一句）。沒有的是 `null`。

### `GET /api/assistant/week?start=<週一>`

不是週一或還沒開始的週回 400。`meta.schema_version` 是 1。

| 欄位 | 內容 |
|---|---|
| `week` | `start, end, sessions, days, moving_s, distance_km, climbing_m, tss` |
| `typical` | 前四週的平均 `moving_s, distance_km, climbing_m, tss, sessions`；前四週沒有活動是 `null` |
| `load` | `{before, end}`，各是 `date, ctl, atl, tsb`：前一個週日、那個週日（這一週還沒過完就是今天） |
| `rules` | `[{id, title, level, value, judgment, why, action, source, over}]`，以那個週日為準。`level`：`good｜watch｜bad｜info｜na`。`over`：這條在說增加太快或太累。`id: "volume"` 多一個 `about_week`：網站這條規則看的是「上一個完整週」，所以講的是 `about_week` 那一週，不是查的這一週 |
| `phase` | `label, goal, start, end` 或 `null` |
| `next_race` | 從今天算的下一場 `name, date, priority, distance_km, climbing_m, days_to` 或 `null` |
| `health` | 那週到今天的 `[{kind: injury｜illness｜pain, from, to, area, label}]`，還沒好 `to` 是 `null` |
| `blackouts` | 跟那週重疊的不排課日期 `[{start, end, label}]`（休息日不算） |
| `days` | 七天，每天 `{date, sessions, unmatched_activities}`。`sessions`：`uid, day, kind, title, minutes, distance_km, climb_m, target, state, status, activity, vs`；`activity` 是 `{date, moving_s, tss, category}` 或 `null`，`vs` 是 `{actual, grade}` 或 `null`。`unmatched_activities`：`date, moving_s, tss, category` |
| `plan` | `stored.sessions`：那週一起 14 天，每筆 `uid, day, kind, title, minutes, distance_km, climb_m, target, state, deleted, overhard`；`auto`：`log`（那週一往前 28 天到現在，`id, at, status`）、`pending`（`id, at, status` 或 `null`） |
| `sync` | `state`（`coros_last_sync_at, tp_last_sync_at`）、`failures`（`[{source, at, error, error_count}]`）、`last_ok_at` |

課表算不出來時 `days`、`plan` 是 `null`，多一個 `error`；其他欄位照給。

## 寫

- `POST /api/assistant/changes/{id}/approve`、`/reject`、`/undo`：跟網站上按「同意」「拒絕」「復原」呼叫同一段程式，回 `{id, action, status, push}`。
- `POST /api/assistant/events`：新增一場單日賽事。`name`、`date`、`priority`（`A｜B｜C`）必填；`kind`（`race｜road｜baiyue｜other`，預設 `race`）、`distance_km`、`climbing_m` 選填。
- `PATCH /api/assistant/events/{id}`：只能改 `name`、`date`、`priority`、`distance_km`、`climbing_m`，其他欄位照舊。
- `DELETE /api/assistant/events/{id}`：一律 403，刪賽事只能在網站上。

新增或改賽事回 `{event, replan}`。`replan: "started"` 是已經在背景照新的賽事重排（有風險的改動照樣等同意，過一會兒看 `changes`）；`"auto_off"` 是自動調整關著，要自己到課表頁按重算。
