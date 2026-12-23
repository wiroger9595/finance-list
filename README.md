# Finance List

Eda 原始資料匯入 → 報表計算 → CRM 出入金批次 → Lark 審核報表。

目前完成到 **Phase 3**：匯入、欄位對照設定、網頁骨架與存取控制。
報表計算（Phase 4-5）、CRM 批次 CSV（Phase 6）、Lark 報表（Phase 7）等業務規則
確認後再做，詳見下方「尚未實作」。

## 技術

Python 3.12 / FastAPI + Jinja2 伺服器渲染 / SQLAlchemy 2 + Alembic / openpyxl / pytest。

資料庫兩種後端共用同一份程式碼：本機 SQLite 檔，或 Turso（libSQL）雲端。
沒有前端 build 流程，部署就是一個 uvicorn process。

## 從零啟動

```bash
uv venv --python 3.12 .venv
uv pip install -e '.[dev]'

cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # 填進 FL_SECRET_KEY

./run.sh dev          # 會自動跑 migration，然後起在 http://127.0.0.1:8000
```

`run.sh` 啟動時會先印出連的是哪個資料庫，也可以單獨問：

```bash
.venv/bin/python manage.py info
#  資料庫後端: Turso (xxx.turso.io)   或   本機 SQLite (…/data/finance.db)
```

另開一個終端機建第一個帳號（網頁沒有註冊功能，帳號一律由這裡開）：

```bash
.venv/bin/python manage.py create-user robert --display-name Robert
```

上 server：`./run.sh prod`（綁 127.0.0.1，前面放反向代理），並把 `.env` 的
`FL_SECURE_COOKIE` 設為 `true`、`FL_DEBUG` 設為 `false`。

## 資料庫後端

`.env` 裡有 `DB_URL` + `DB_TOKEN` 就連 Turso，沒有就用本機 `data/finance.db`。
這兩個刻意不帶 `FL_` 前綴，直接吃 Turso CLI 產出的名字：

```bash
turso db tokens create <your-db>     # 取得 DB_TOKEN
```

解析優先序是 `FL_DATABASE_URL` > `DB_URL`/`DB_TOKEN` > 本機預設。測試就是靠
`FL_DATABASE_URL` 強制走本機，不會誤打雲端。

### libSQL 的三個坑（都已經處理，改動前先看這裡）

`sqlalchemy-libsql` 0.2.0 + `libsql-experimental` 0.0.55 沒有完整實作 DBAPI 2.0，
踩到的三個地方都寫在程式碼註解裡：

| 症狀 | 位置 |
|---|---|
| `401 Unauthorized: empty JWT token` —— token 必須走 `connect_args`，URL 上的 `?authToken=` 無效 | `app/config.py` |
| 違反唯一約束丟裸 `ValueError` 而不是 `IntegrityError` | `app/errors.py` |
| 寫 BLOB 炸 `module 'libsql_experimental' has no attribute 'Binary'` | `app/models.py` 的 `Blob` |

### 效能：寫入一定要批次

Turso 每個 statement 是一次網路往返，實測 **92 ms**。五千列的匯入：

| 寫法 | 5000 列 |
|---|---|
| ORM 逐筆 `session.add()` | 460 秒 |
| `session.execute(insert(M), [...])`（insertmanyvalues） | 459 秒 —— **沒有幫助**，只有需要 RETURNING 時才會合併 |
| `insert(M).values([...])` 每批 500 | **1.9 秒** |

所以 `service.py` 的 `_bulk_insert` 走第三種。新增大量寫入的程式碼時照著做，
不要用 ORM 逐筆 add。

## 怎麼用

1. **對照設定** → 新增來源格式（代號、csv/xlsx、工作表、標題在第幾列）。
2. 在該格式下新增欄位對照：來源欄名 → 內部欄位 + 轉換方式。
   - `money` 存成整數 micro-USD，`account_no` 保留前導零，`email` 轉小寫並驗格式。
   - 日期不是 ISO 格式就寫明，例如 `date:%d/%m/%Y`；系統不會猜 03/04 是幾月幾日。
3. **匯入紀錄** → 選格式、上傳檔案 → 進入預覽頁。
4. 預覽頁會顯示成功列數、失敗列（列號＋原因＋原始內容）、前 20 列資料。
   確認無誤按「確認匯入」；不要的話按「丟棄這批」。

## 幾個刻意的設計

- **金額全程不經過 float。** DB 存整數 micro-USD（1 USD = 1,000,000），
  運算用 `Decimal`，只有輸出時才格式化。`app/money.py` 會直接拒絕 float 輸入。
- **重複匯入擋在資料庫層。** `import_batch` 上有 partial unique index
  （`file_sha256` where `status='committed'`），不是靠應用層比對，所以兩個分頁
  同時送出同一個檔也只有一個收得進去。
- **兩段式匯入。** 上傳後是 `parsed`，確認後才 `committed`。`parsed` 批次不佔
  「同檔案只能匯入一次」的名額，丟棄後可以重新上傳。
- **解析失敗的列不丟棄。** 全部寫進 `import_error`，列號對得上原檔。有錯誤列時
  要操作者明確勾選才能只收成功的列。
- **格式變動不改程式碼。** 轉換規則全在 `field_mapping` 表，Eda 改欄名時改設定即可。
- **不用 pandas。** 整欄型別推斷會把帳號 `0012345` 吃成數字、把金額變 float，
  而且出錯時指不出列號。這裡逐格顯式轉型。
- **原始檔存進資料庫，不放本機磁碟。** DB 在 Turso 上而程式可能換機器跑，
  檔案留在磁碟的話 server 一重建就回溯不到來源了。放獨立的 `import_file` 表，
  列表頁才不會把幾百 MB 的 BLOB 一起撈回來。xlsx 本身是 zip，三千列實測 61 KB。

## 測試

```bash
.venv/bin/pytest                                   # 78 項，跑本機 SQLite，約 2 秒
FL_TEST_TURSO=1 .venv/bin/pytest tests/test_turso_integration.py   # 5 項，打真實 Turso
```

日常測試跑本機 SQLite：快，又不吃 Turso 額度。但兩個後端行為確實不同
（上面那三個坑就是），所以另有一組整合測試連真的 Turso 跑完整匯入流程、
驗證防重真的擋得住、釘住例外型別的差異。**改到 DB 相關的程式碼時兩組都要跑。**

涵蓋金額精度、CSV/Excel 解析（含 cp950、科學記號、空列）、欄位轉換、
匯入防重（含兩批同檔案搶 commit）、錯誤列保留、批次寫入的 statement 數量、
原始檔 BLOB 往返、登入與導向安全。

## 目錄

```
app/
  money.py            金額轉換，整個系統唯一碰金額格式的地方
  models.py           資料表（含 libSQL 相容的 Blob 型別）
  errors.py           跨後端的約束錯誤判斷
  config.py / db.py   設定與連線（後端選擇、SQLite 的 foreign_keys/WAL）
  auth.py / audit.py  登入與稽核軌跡
  importing/
    parser.py         檔案 → 逐列文字值
    mapper.py         文字值 → 正規化欄位（吃 field_mapping 設定）
    service.py        兩段式匯入、防重
  routes/ templates/  網頁
migrations/           Alembic
manage.py             建資料表、開帳號、查目前連哪個 DB
run.sh                啟動
```

## 尚未實作

| 階段 | 內容 | 卡在哪 |
|---|---|---|
| 4 | R／W 專案報表計算 | 報表欄位、計算規則、期間定義待確認 |
| 5 | Excel 匯出 | 同上 |
| 6 | CRM 出入金 CSV 與批次防重 | `principal_channel` 允許值、cent 換算規則 |
| 7 | Lark 審核報表 | 欄位待確認 |

`cash_movement`、`crm_batch` 等資料表刻意還沒建 —— 等規則定案後再加 migration，
不先放空表。
