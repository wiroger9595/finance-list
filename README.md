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

另開一個終端機建第一個帳號（網頁沒有註冊功能，第一個帳號一定要從這裡開）：

```bash
.venv/bin/python manage.py create-user robert --display-name Robert \
  --email robert.chen@bksmarkets.com
```

`--role` 預設是 `admin`，之後的人請用網頁上的「帳號管理」開。權責分離不讓上傳
資料的人自己確認匯入，但 **admin 豁免** —— 一個帳號也跑得完整條流程。

`run.sh` 每次啟動都會先跑 `alembic upgrade head`。但 **`--reload` 只重載 Python
程式碼，不會重跑那一段** —— 所以開著 server 的期間 git pull 到新的 migration 時，
程式碼會比資料表新。app 啟動時會檢查版本，落後就直接拒絕啟動並列出差哪幾支，
不會讓你點到某一頁才爆 `no such column`（`app/schema.py`）。遇到就把 server
重開一次。

上 server：`./run.sh prod`（綁 127.0.0.1，前面放反向代理），並把 `.env` 的
`FL_SECURE_COOKIE` 設為 `true`、`FL_DEBUG` 設為 `false`。

## 角色與權限

四個角色，都在 `app/permissions.py` 裡，改權限只改那一個檔：

| 角色 | 能做什麼 |
|---|---|
| 系統管理 `admin` | 全部，含帳號管理與作廢匯出 |
| 財務操作 `operator` | 上傳、丟棄批次、改對照設定、產出匯出檔 |
| 審核主管 `reviewer` | 確認匯入、標記已上傳 CRM、作廢匯出、產出匯出檔 |
| 唯讀 `viewer` | 只能看：總表、週表、匯入紀錄、匯出紀錄與匯出預覽 |

兩條規則值得單獨記住：

- **權責分離**：上傳批次的人不能自己確認匯入，**但 admin 豁免**。admin 本來就
  能開帳號、改角色、重設別人密碼登入成對方，閘門對他只是形式；財務操作與審核
  主管繞不過去，對他們是真的。admin 自審時預覽頁會寫明「沒有第二個人看過」。
  丟棄不擋 —— 丟的是還沒入帳的解析結果，沒有重複入帳的風險。
- **唯讀不能產出匯出檔**。產檔會寫 `export_record`、在來源列蓋 `export_code`，
  蓋過的列之後會被「排除已匯出」篩掉 —— 那會影響別人下次撈到什麼，不是唯讀。

作廢匯出（`export.void`）也是 admin + 審核主管。**已確認上傳 CRM 的批次不能
作廢** —— CRM 的批次上傳沒有任何防重機制，那邊已經真的入帳了，作廢重出就是
第二次入帳而我們擋不住。要更正只能產生方向相反的沖銷列，走新的批次上傳。
`generated` 的可以作廢，它帶走的列會回到「尚未匯出」可以重出，作廢原因必填。

權限不足會看到 403 頁，而且在 `audit_log` 留一筆 `perm.denied`。
`tests/test_rbac_routes.py` 會掃過所有路由，新增端點忘了掛權限時測試會點名它。

### 設定與忘記密碼

**沒有人知道別人的密碼，包含系統管理員。** 建立帳號時不設初始密碼，系統寄一條
連結給本人，由他自己設定；忘記密碼時管理員按「寄設定密碼連結」，流程一樣。

連結怎麼運作：用 `FL_SECRET_KEY` 簽出來，帶著簽發當下的密碼指紋，預設 24 小時
有效。**只能用一次** —— 設完新密碼指紋就變了，同一條連結立刻失效。沒有 token
資料表，所以也沒有過期資料要清。

| 誰忘記 | 怎麼辦 |
|---|---|
| 一般使用者 | 找系統管理員，在「帳號管理」頁按「寄設定密碼連結」 |
| 其中一個管理員 | 同上，由另一個管理員寄 |
| **最後一個管理員** | 只能在本機跑 `.venv/bin/python manage.py reset-password <帳號>` |

最後那條是唯一的自救路徑，因為 Render 免費方案沒有 Shell。能跑的前提是人在
一台 clone 過這個 repo、且 `.env` 有 `DB_URL` / `DB_TOKEN` 的機器前面。

要收回一條已經寄出去的連結，就停用那個帳號 —— 簽出去的 token 在有效期內無法
單獨作廢，這是不建 token 表換來的代價。

**沒有 email 的帳號寄不出連結**，帳號管理頁會把它標成「未填 email」。`manage.py
create-user` 的 `--email` 也要記得帶。

寄信目前是 `FL_MAIL_BACKEND=log`，信只寫進 log 不真的寄出去 —— 本機開發時從
log 把連結複製起來就能點。要真的寄信得先接上寄信服務（見 `app/mailer.py`）。

## 部署到 Render

目前跑在 Render 免費方案：<https://finance-list.onrender.com>（Singapore region，
推上 GitHub `main` 就自動部署）。repo 裡**沒有** `render.yaml`，下面這些都設在
Render dashboard 上，改動前先看這張表：

| 項目 | 值 | 為什麼是這個值 |
|---|---|---|
| Build Command | `pip install .` | 專案用 setuptools，Render 自動填的 `poetry install` 會失敗（沒有 `poetry.lock`） |
| Start Command | `alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port $PORT` | 免費方案鎖住 Pre-Deploy Command，migration 只能塞進 start command；`--host 0.0.0.0` 也是必要的，`run.sh prod` 綁的 127.0.0.1 會被 Render 判定沒啟動成功 |
| `PYTHON_VERSION` | `3.12.13` | **不能拿掉。** Render 預設抓最新的 Python，而 `libsql-experimental` 0.0.55 在 PyPI 上的 manylinux wheel 最高只到 cp313；沒 wheel 就改用 maturin 現場編 Rust，Render 的 build 環境編不起來 |
| 其他環境變數 | `FL_SECRET_KEY`、`FL_SECURE_COOKIE=true`、`FL_DEBUG=false`、`DB_URL`、`DB_TOKEN` | 與 `.env` 同名同義 |

開帳號：免費方案沒有 Shell，`manage.py create-user` 只能在本機跑 —— 但本機 `.env`
與 Render 連的是同一個 Turso DB，本機建完雲端立刻能用。日常開帳號走網頁的
「帳號管理」頁（admin 限定），CLI 只用來開第一個管理帳號。

免費方案的脾氣：閒置 15 分鐘休眠、喚醒約 50 秒；750 instance 小時／月由整個
workspace 的 free service 共用（休眠期間不計）。免費 Postgres 建立 30 天後就過期，
所以資料庫繼續用 Turso，不用 Render 自己的。

自架 server 走上面的 `./run.sh prod`，這一節不適用。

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
   - `decimal_text` 解得出就正規化、解不出原文照存（總表列 86 的匯率是
     `HKD7.83651`，那是「這列要人工指定匯率」的記號，不是髒資料）。預覽頁會
     把這種列標出來，但不算錯誤列。
   - `bonus_day` 是**一欄拆兩欄**：「每月 02 號」→ 號數 2；「出金／平倉／
     周年(已平倉)」→ 狀態。對照頁上還是只有一個「紅利日」要對。
   - 日期不是 ISO 格式就寫明，例如 `date:%d/%m/%Y`；系統不會猜 03/04 是幾月幾日。
3. **匯入紀錄** → 選格式、上傳檔案 → 進入欄位對照頁。
4. 對照頁列出檔案實際的欄位，確認每個內部欄位要從哪一欄讀。**每次匯入都會經過
   這一關，欄名全部對得上也一樣**；下拉選單已經依上一批成功匯入的對照選好，
   通常直接按「繼續預覽」。改在這裡的配對只套用這一批，不會動到對照設定。
5. 預覽頁會顯示成功列數、失敗列（列號＋原因＋原始內容）、前 20 列資料。
   確認無誤按「確認匯入」；不要的話按「丟棄這批」。

## 幾個刻意的設計

- **金額全程不經過 float。** DB 存整數 micro-USD（1 USD = 1,000,000），
  運算用 `Decimal`，只有輸出時才格式化。`app/money.py` 會直接拒絕 float 輸入。
- **重複匯入擋在資料庫層。** `import_batch` 上有 partial unique index
  （`file_sha256` where `status='committed'`），不是靠應用層比對，所以兩個分頁
  同時送出同一個檔也只有一個收得進去。
- **三段式匯入。** 上傳後是 `awaiting_mapping`，確認欄位對照後是 `parsed`，
  確認匯入後才 `committed`。只有 `committed` 佔「同檔案只能匯入一次」的名額，
  前兩個狀態丟棄後都可以重新上傳。
- **欄位對照是每次都要過的閘門，不是對不上時的補救。** Eda 隨時可能改欄位，
  而匯進來的是要發錢的資料，所以停下來讓人看過是故意的。對照的結果以快照
  （`import_batch.mapping_snapshot`）跟著批次存起來 —— 設定之後怎麼改，都不會
  改變「這批資料當時是怎麼讀進來的」。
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
.venv/bin/pytest                                   # 600 項，跑本機 SQLite，約 45 秒
FL_TEST_TURSO=1 .venv/bin/pytest tests/test_turso_integration.py   # 7 項，打真實 Turso
```

日常測試跑本機 SQLite：快，又不吃 Turso 額度。但兩個後端行為確實不同
（上面那三個坑就是），所以另有一組整合測試連真的 Turso 跑完整匯入流程、
驗證防重真的擋得住、釘住例外型別的差異。**改到 DB 相關的程式碼時兩組都要跑。**

涵蓋金額精度、CSV/Excel 解析（含 cp950、科學記號、空列）、欄位轉換、
匯入防重（含兩批同檔案搶 commit）、錯誤列保留、批次寫入的 statement 數量、
原始檔 BLOB 往返、登入與導向安全。

`tests/fixtures/w-project-sample.xlsx` 是 Eda 的總表樣本（姓名、帳號、單號都是
代號，金額是測試數值）。`tests/test_w_master_import.py` 拿它真的匯一次，釘住的是
**來源檔的事實**而不是程式行為：紅利日只有四種樣式、係數只有 20 與 18、天數全是
30、匯率是文字的只有列 86。Eda 的檔變了會先在這裡炸，而不是等報表算出錯的數字。

那一組裡有 5 條 `strict xfail`：總表的 `(買入帳號, 進場日期)` 並不唯一，371 個
資料列只有 350 個相異身分，而重複的是**不同的錢**。身分模型要怎麼改還沒定案，
修好之後那幾條會變成 XPASS。

## 目錄

```
app/
  money.py            金額轉換，整個系統唯一碰金額格式的地方
  models.py           資料表（含 libSQL 相容的 Blob 型別）
  errors.py           跨後端的約束錯誤判斷
  config.py / db.py   設定與連線（後端選擇、SQLite 的 foreign_keys/WAL）
  auth.py / audit.py  登入與稽核軌跡
  permissions.py      角色與權限矩陣（唯一真相來源）
  users.py            帳號管理與兩道護欄
  reset_tokens.py     設定密碼的一次性連結（簽章式，不進 DB）
  mailer.py           寄信介面與信件文案（預設只寫 log）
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
