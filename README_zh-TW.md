# Woow Podman Omnigent

[![Podman](https://img.shields.io/badge/Podman-%E2%89%A54.9%20rootless-892CA0)](https://podman.io)
[![Quadlet](https://img.shields.io/badge/units-Quadlet%20%2B%20systemd-orange)](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)
[![Omnigent](https://img.shields.io/badge/omnigent-0.23.0-blueviolet)](https://github.com/omnigent-ai/omnigent)
[![pi-coding-agent](https://img.shields.io/badge/pi--coding--agent-0.85.1-blue)](https://www.npmjs.com/package/@earendil-works/pi-coding-agent)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[English](README.md) · **繁體中文**

把 [Omnigent](https://github.com/omnigent-ai/omnigent)（open-source meta-harness）封裝成
rootless Podman 三容器組，由 systemd 監管：**Postgres**、上游 **server**，以及一個
**常駐 runner**，讓 Web UI 開的每個 session 都能選 `pi` harness。

> ### 請輪替曾被提交的憑證
>
> 在這次變更之前，`quadlet/omnigent-postgres.container`、`-server.container`、
> `-runner.container` 以明碼帶著資料庫密碼與 admin 帳密，而且 `install.sh` 會在首次開機用它
> 建立 admin。**那些值存在一個公開 repository 的 git 歷史中，無法刪除。** 任何跑過它們的主機
> 都必須立刻輪替：
>
> ```bash
> scripts/rotate-secrets.sh --all      # 輪替資料庫、admin 與操作帳號密碼
> ```
>
> 其他使用相同字串的系統也應視為已外洩。新安裝會自行產生 podman secret，不會把明碼寫到磁碟。

---

## 提供什麼

| | |
|---|---|
| **Web UI** | 預設 `http://127.0.0.1:8000/`；對外門面是同一台主機上的 tailnet 或 tunnel |
| **Server** | 上游 `ghcr.io/omnigent-ai/omnigent-server:v0.23.0` 的 WOOW 原生 MCP 版本，以 tag 加映像 digest 固定，不自行建置 |
| **Database** | 自己的 `postgres:16.15-alpine3.24` 容器（以 digest 固定）與 volume，永不對外 publish |
| **Runner** | 常駐 sidecar，內含 pi 0.85.1 與 `pi-code` wrapper，掛在 `/data/pi-agent`；自己維持登入有效，主機常駐程式掛掉時會重新啟動 |
| **Secrets** | 安裝時產生的 podman secret：資料庫密碼（檔案掛載）、`DATABASE_URL`、admin 密碼（僅 server）、操作帳號密碼（僅 runner） |
| **監管** | `systemd --user` Quadlet 單元、Postgres 真正的就緒 gate、30 秒健康檢查 timer |

---

## 安裝

rootless podman >= 4.9（在 4.9.3 測試）、systemd 255、啟用 linger，另需 `curl` 與 `jq`。

```bash
git clone https://github.com/WOOWTECH/Woow_podman_omnigent_package.git
cd Woow_podman_omnigent_package
scripts/install.sh                       # 或：scripts/install.sh --port 18000
```

`scripts/install.sh` 可重複執行，它會：

1. 檢查主機（不是 root、podman >= 4.9、有 Quadlet 產生器、`systemctl --user` 可用）並啟用 linger；
2. 第一次執行時從 [`config/omnigent.env.example`](config/omnigent.env.example) 建立
   `~/.config/omnigent/omnigent.env`（0600）；`--port N`、`--bind ADDR`、`--pi-state MODE`、
   `--set KEY=VALUE` 會修改設定並存回該檔；
3. 若已有不受 Quadlet 管理、名為 `omnigent-postgres`／`omnigent-server`／`omnigent-runner`
   的容器（Quadlet 用 `podman run --replace` 啟動），或選用的埠號已被占用，或
   `omnigent-postgres-data` volume 存在但沒有對應的密碼 secret，就拒絕繼續；
4. 用 env 檔渲染 [`quadlet/`](quadlet/) 與 [`systemd/`](systemd/)（`@@VAR@@` 標記，白名單在
   `quadlet/render-vars`），並在安裝任何東西 **之前** 用 podman 4.9.3 產生器與
   `systemd-analyze --user verify` 檢查；
5. 當 `localhost/woow-omnigent-runner:<VERSION>` 不存在時建置（`--rebuild` 強制、`--no-build`
   禁止），並先拉好固定版本的 server 與 Postgres 映像；
6. 缺少時建立 podman secret，並且每次都由資料庫密碼重新推導 `DATABASE_URL`，兩者不會不同步；
7. 只安裝有變更的檔案，只重啟檔案有變更的單元；
8. server 在對外服務前透過 `OMNIGENT_ACCOUNTS_INIT_ADMIN_*` 建立 admin，接著邀請並註冊非管理員的
   日常操作帳號；等兩個容器 healthy，然後執行
   [`tests/smoke.sh`](tests/smoke.sh)。

`scripts/install.sh --dry-run` 會渲染並驗證、回報將變更什麼，但不做任何變更。

### 首次登入

```bash
podman secret inspect --showsecret --format '{{.SecretData}}' omnigent-runner-password
```

透過 tailnet／tunnel 開啟 Web UI（或 `ssh -L 8000:127.0.0.1:8000 <host>` 後開
<http://localhost:8000>），以 env 檔中的 `OMNIGENT_RUNNER_USERNAME` 登入。這是日常使用的非管理員
帳號，runner 也用它登入，因此能看到自己的 host；`omnigent-admin-password` 只供帳號管理使用。
private pi 模式下，替 runner 做一次 pi 登入；啟動互動介面後輸入 `/login`，
再依供應商畫面完成授權：

```bash
podman exec -it omnigent-runner pi
```

### Runner 如何登入

Runner 是一般的 Omnigent *host*。它用和 `omnigent login` 相同的方式登入：`POST /auth/login`
帶 `issue_refresh`，再以 CLI 自己的 `store_token` 存起來，所以主機常駐程式能用 refresh grant
換發 access token，不會在 8 小時的 session token 到期後離線。之後 `omnigent-runner-loop` 每
`OMNIGENT_RUNNER_CHECK_INTERVAL` 秒（預設 60）巡檢一次：refresh grant 達到絕對效期（server 端的
`OMNIGENT_GRANT_MAX_LIFETIME_DAYS`：這裡是 365 天，和 WOOW PaaS server 相同；上游預設 30 天）時，
用該帳號的密碼 secret 重新登入；常駐程式
行程死掉時重新啟動它。密碼只以環境變數交給 runner，不會被印出，也不會出現在命令列。

**Host 屬於註冊它的帳號。** `GET /v1/hosts` 只列出呼叫者自己的 host，要在別的帳號的 host 上啟動
是 403（在 0.19.1 與 0.21.0 上實測）。Runner 以誰登入，就只有那個帳號能在 Host picker 看到並使用這個
runner；目前就是 `OMNIGENT_RUNNER_USERNAME` 指定的帳號。容器被重建（每次
`systemctl --user restart omnigent-runner` 都會）會註冊一個新的 host，舊的留下來顯示為 *offline*。

### 設定

編輯 `~/.config/omnigent/omnigent.env` 後重新執行 `scripts/install.sh`；管理員帳號、網址與功能旗標也可以用下面的設定頁。

| 鍵 | 預設 | 說明 |
|----|------|------|
| `OMNIGENT_BIND` | `127.0.0.1` | 發布位址；可用區網 IP，拒絕 `0.0.0.0`。 |
| `OMNIGENT_PORT` | `8000` | Web UI 的主機埠號。 |
| `OMNIGENT_ACCOUNTS_BASE_URL` | *（空）* | 邀請連結與 OAuth 轉址用的公開／tailnet URL；留空由上游自行推導。 |
| `OMNIGENT_MCP_PUBLIC_BASE_URL` | *（空）* | 完整的外部 MCP 基底網址，見「外部 MCP URL」。 |
| `OMNIGENT_FEATURES` | `usage_page,harness_install` | server 的功能旗標，以逗號分隔；`-名稱` 關閉預設功能。不認得的名稱會讓 server 無法啟動。 |
| `OMNIGENT_ADMIN_USERNAME` | `admin` | 管理員，密碼在 `omnigent-admin-password`；不存在時 install 會建立並設為管理員。runner 不持有其密碼。 |
| `OMNIGENT_RUNNER_USERNAME` | `operator` | 日常非管理員帳號；runner 以此登入。 |
| `OMNIGENT_PI_STATE` | `private` | `private`（自己的 volume）或 `shared`（pi-web 的 `pi-agent-data`）。 |

#### 設定頁：Cockpit 或 `scripts/settings.py`

WOOWTECH Cockpit 的 **工具 → 應用軟體 → Omnigent → 設定** 提供與 WOOW Home Assistant 外掛「設定」頁相同的項目：
管理員帳號、管理員密碼、對外網址（base_url）、MCP 對外網址與功能旗標（外掛的 `env_vars` 沒有對應項目）。
頁面執行本套件的 `scripts/settings.py`，位置是 `install.sh` 記錄在 `~/.config/omnigent/package-dir` 的目錄；
也可以直接在 shell 使用：

```bash
scripts/settings.py get                                   # 設定值、管理員密碼狀態、上次套用結果
echo '{"base_url": "https://omni.example.com"}' | scripts/settings.py apply
scripts/settings.py show-password                         # 只在保存的密碼仍是帳號密碼時顯示
```

`apply` 先檢查所有值，把新管理員密碼存進 `omnigent-admin-password`，再以使用者 systemd 的暫時服務
（`omnigent-settings-apply`）執行 `scripts/install.sh --set …`，所以關閉瀏覽器不會中斷。進度與結果在
`~/.local/state/omnigent/settings-apply.json`（紀錄：`settings-apply.log`），都不含密碼。
`scripts/backup.sh` 會把這份狀態存進備份，`scripts/restore.sh` 會把它放回；還原後設定頁顯示的是備份當時的
上次套用，不會是備份之後的套用。
送 `{}` 會以 `bound-action-required` 拒絕（重試及同步管理員必須使用綁定作業的明確動作）；有指定設定但值都和目前相同時，會以 `no-change` 回覆「設定沒有變更。」。
舊版 Cockpit 無法執行這兩個動作，請先把 Cockpit 更新到 2026.12.12.1 以上、再更新本套件，重新讀取設定後選擇對應動作。
舊版 Cockpit 配舊套件仍可能以空請求重播，升級前請勿使用該操作。

每次 `install.sh`（因此每次升級）都會讓管理員帳號跟上設定，並採「後改的為準」，與外掛 0.1.29 相同：

- 帳號不存在就以保存的密碼建立為管理員，原本的管理員帳號不受影響；已是成員就設為管理員並改用保存的密碼。
- 在這裡設定的密碼會套用，帳號原本的登入全部失效：瀏覽器工作階段、runner 的登入授權與它的 MCP 連線網址。
- 保存的密碼套用之後，若在 Omnigent 內改過密碼（帳號 → 變更密碼），會保留 Omnigent 的密碼，沒有人被登出；
  頁面會說明這個狀態，且無法顯示該密碼（Omnigent 只存雜湊）。要從頁面重設，輸入新密碼即可，與之前相同也可以。
- 為了知道上次套用的值，`scripts/admin-sync.sh` 在 server volume 的 `/data/admin-sync.json` 保存紀錄
  （Omnigent 的密碼雜湊，不是密碼；包含在備份中）。從 0.21.0-3 更新後的第一次 `install.sh` 沒有紀錄：
  若密碼不同就保留帳號現有密碼，並把保存的密碼記為已套用。
- `scripts/admin-sync.sh sync` 在讀取或更動帳號之前，會先等到 omnigent-server 裡新開的程式查得到資料庫
  主機、也連得上它的連接埠，最多等 `OMNIGENT_ADMIN_SYNC_DB_WAIT` 秒（預設 120；0 表示不等）。第一次安裝時，
  runner 容器剛加入網路後的一段時間內，可能查不到 omnigent-postgres，即使 `/health` 已經有回應。每次失敗
  都會記錄；超過上限就以 `database-unreachable` 停止，不做任何更動。

Web UI 的 **設定 → 分享**（僅管理員）可以在執行中覆寫 server 的分享預設值：分享模式、公開存取、
公開連結最多能做什麼，以及哪些新 session 一開始就公開。每項覆寫是 `/data` 裡的一個小檔案，也就是
`OMNIGENT_ADMIN_CREDENTIALS_PATH` 所在的目錄（上游沿用的舊名稱，不會寫出任何帳密檔），所以它在
`omnigent-server-data` volume 上，重啟和升級都會保留，也包含在備份裡。覆寫優先於單元檔的預設值：
在那裡打開的公開存取會一直開著（即使有 `OMNIGENT_PUBLIC_SHARING=0`），直到在那裡關掉為止。

### pi state：private 或 shared

- **private**（預設）：runner 使用本套件擁有的 `omnigent-pi-data`。需要在 runner 內做一次
  在互動介面輸入 `/login` 完成供應商授權。登入狀態會被 `scripts/backup.sh` 備份，`uninstall.sh --purge` 會刪除它。不與 pi-web 共用，
  因此沒有 pi 版本落差問題。
- **shared**（`--pi-state shared`）：runner 掛載
  [`Woow_podman_pi_agent_package`](https://github.com/WOOWTECH/Woow_podman_pi_agent_package)
  擁有的 **`pi-agent-data`**，看得到 pi-web 的 provider 登入、sessions 與 skills。此時 runner 單元
  *參照* 那個套件的 `pi-agent-data.volume`，因而取得真正的
  `Requires=pi-agent-data-volume.service`；若該單元未安裝，install.sh 會拒絕此模式（在 podman
  4.9.3 上，指向不存在的 `.volume` 會無聲變成空的 `systemd-pi-agent-data`）。本套件不會安裝、
  標記、備份或刪除 `pi-agent-data`：**`--purge` 碰不到它。** 請讓兩邊的 pi 版本保持一致，
  磁碟格式沒有版本控制。

### 啟動順序

先是 `omnigent-network` 與各 volume 單元，接著 `omnigent-postgres`——它要等到
`ExecStartPost=` 的 gate 看到 Postgres 接受 TCP 連線才會變成 *active*（podman 4.9.3 會忽略
`Notify=healthy`，這個 gate 才讓 `Requires=`／`After=` 真的有意義），然後是 `omnigent-server`，
最後是 `omnigent-runner`。

---

## Secrets

| podman secret | 內容 | 容器如何取得 |
|---|---|---|
| `omnigent-postgres-password` | 資料庫角色密碼 | `type=mount` + `POSTGRES_PASSWORD_FILE`，不會出現在 `podman inspect` |
| `omnigent-database-url` | `postgresql+psycopg://omnigent:<密碼>@omnigent-postgres:5432/omnigent` | server 的 `type=env DATABASE_URL` |
| `omnigent-admin-password` | admin 帳號密碼 | server 的 `type=env OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD` |
| `omnigent-runner-password` | 非管理員操作帳號密碼 | runner 的 `type=env OMNIGENT_RUNNER_PASSWORD` |

四者都在安裝時由 `/dev/urandom` 產生，透過 pipe 建立（不經過 argv、log 或 xtrace），
`install.sh` 不會覆寫既有的值。env 檔裡沒有任何密碼。

**注意（podman 4.9.3，已驗證）**：`type=env` 的 secret 值 *會* 出現在執行中容器的
`podman inspect`，所以只要能使用這個使用者的 podman socket（例如本機的 podman MCP server），
就能讀到 `DATABASE_URL` 與帳號密碼。它們仍然不在 git、單元檔、`systemctl --user cat`、
容器建立指令與 journal 中。資料庫密碼本身以檔案掛載，不受此影響。

輪替：

```bash
scripts/rotate-secrets.sh --db       # ALTER ROLE + 兩個資料庫 secret + 重啟 server
scripts/rotate-secrets.sh --admin    # 經 accounts API 修改 admin 密碼
scripts/rotate-secrets.sh --runner   # 修改操作帳號密碼並重啟 runner
scripts/rotate-secrets.sh --all      # db + admin + runner；無 TTY 時輸入兩行密碼
```

---

## Tailnet HTTPS

Web UI 是單純的 React SPA，但瀏覽器信任的來源仍是正確的門面。在這台主機所用的 tailscale 節點
（WOOWTECH 這邊是 `woow-tailscale` 容器）上：

```bash
podman exec woow-tailscale tailscale serve --bg --https=9444 http://127.0.0.1:8000
```

然後在 env 檔設定 `OMNIGENT_ACCOUNTS_BASE_URL=https://<node>.<tailnet>.ts.net:9444` 並重新執行
`scripts/install.sh`，讓邀請連結與轉址指向使用者實際用的名稱。

---

## 升級

```bash
git pull
scripts/upgrade.sh
```

升級到 `0.23.0-1` 會同時改變三件事：server 映像（從 Omnigent 0.21.0 換成 0.23.0 的 WOOW 原生 MCP
版本）、資料庫（server 第一次啟動時執行無法反向的 migration），以及 runner 映像（在主機上依新版號
重建，內含 `omnigent==0.23.0`，Pi 維持 `0.85.1`）。**請先做完整備份**：`scripts/upgrade.sh` 在安裝
任何東西之前會先執行 `backup.sh --stop --include-secrets`，這份備份是回到舊版的唯一方法。升級期間
omnigent-server 與 omnigent-runner 會停止並重新啟動（不只一次）：在這台主機 runner 上執行中的 session
會中斷，連到這個 server 的 agent 會重新連線。小主機上重建 runner 映像需要好幾分鐘。

從 **0.21.0-3 到 0.21.0-7** 升級，`git pull` 後執行 `scripts/upgrade.sh` 就是全部步驟，細節見下方
「從 0.21.0 到 0.23.0」。從 **0.21.0-4 或更早**升級，請先在主機安裝 WOOWTECH Cockpit 2026.12.12.1
以上版本（在 Cockpit 的 checkout 執行 `scripts/manage.py install`）並重新讀取設定頁；舊版 Cockpit
無法對本套件重試或同步保存的管理員密碼。從 **0.21.0-2 或更早**（還沒有原生 MCP）升級，請依
[升級與完整回復流程](docs/mcp-upgrade-rollback.md)操作。

套件固定 WOOWTECH/omnigent `164c61f` 建置的 WOOW 通用 server `tag@digest`，並在
`config/server-image.json` 記錄這次建置：映像內的 `WOOW_BUILD_RECEIPT.json` 加上 registry index
（來源 commit、wheel/UI hash、支援架構與 CI run）。dry-run 檢查這些資料，container smoke 另外比對
實際映像與映像內 receipt。WOOW server 的 build tag 不需要與上游版號字串相同。從 `0.21.0-5` 與
`0.21.0-7` 帶資料升級及完整回復，已在拋棄式 amd64 CI runner（私有 Pi 資料）上跑過；rootless 驗收是
從 `0.21.0-2` 升級。尚未在正式主機、arm64 或共用 Pi 資料模式上驗證。

`upgrade.sh` 先保存舊 units，再執行 `backup.sh --stop --include-secrets`。失敗時放回舊 units，
**保持 runner/server 停止**，印出對應的 `restore.sh --with-secrets` 指令。必須同時還原資料庫、
artifacts、設定與 cookie secret，才能啟動舊映像；只切回 units 無法撤回 Alembic migration。

### 外部 MCP URL

在 `~/.config/omnigent/omnigent.env` 設定 `OMNIGENT_MCP_PUBLIC_BASE_URL`，填入**完整的外部部署
base URL（含 prefix）**，例如 `https://agents.example.com/omnigent`。套件原樣傳入；明確設定時核心
不會再附加 `OMNIGENT_WEB_BASE_PATH`。不要加 `/mcp` 或 profile token。只允許 HTTPS，開發環境的
localhost、127.0.0.1、::1 可用 HTTP；不接受帳密、query、fragment 或 HA ingress 路徑。
留空／舊 env 未提供此欄位時，採可信任的 accounts base URL；只有該 URL 無路徑時才加 web base path。

核可升級後，在 Settings → Admin → Omnigent MCP 驗證連結帳號的密碼並複製網址。UI 使用 API 回傳的
canonical `connection_url`，因此 MCP 與 UI 的 origin 可以不同。Profile URL 是憑證，不放入存取日誌、
截圖或公開報告。反向代理需保留 MCP 路徑，支援 POST/GET/DELETE 與串流，不能要求瀏覽器登入 cookie。
沿用既有 server port、network 與持久化 volumes。

### 從 0.21.0 到 0.23.0

套件 `0.23.0-1` 把 server 升到 Home Assistant add-on 使用的 Omnigent 0.23.0（同一個 WOOW 原生 MCP
wheel 與網頁介面）。server 第一次啟動時會執行 18 個上游 revision 加上一個合併 revision（共 19 個新的 migration 檔）：上游 0.22、0.23
的資料庫 migration（其中兩個是上游自己的合併點）與 WOOW 的合併 revision `zb4c5d6e7f80`，無法反向：`scripts/upgrade.sh` 會先做完整備份，要回到舊版只能用該備份走
[完整回復流程](docs/mcp-upgrade-rollback.md#full-rollback)。

- 升級時為了備份會先停止 omnigent-server 與 omnigent-runner，接著下載新的 server 映像、在主機上依新
  版號重建 runner 映像，再重新啟動：在這台主機 runner 上執行中的 session 會中斷，期間網頁無法使用。
- `OMNIGENT_FEATURES` 維持 `usage_page,harness_install`。0.23.0 預設開啟更多功能；
  `custom_agents_settings_ui` 已退役（只記警告），其他不認得的名稱會讓 server 無法啟動。
- 使用原生 harness 的 agent 改用 harness 自己的 shell 與檔案工具，不再使用 Omnigent 的 `sys_os_*`。
- `.github/workflows/omnigent-023.yml` 在拋棄式 amd64 runner（私有 Pi 狀態）上驗證：全新安裝；從
  `0.21.0-5` 與 `0.21.0-7` 的 git checkout 帶真實資料升級（兩個帳號、含項目與權限的 session、agent、
  暫停的 automation、artifact、features 設定與 Settings > Sharing 選項），升級後逐筆檢查；runner
  不經任何模型經由 server 完成一個簡單任務；再走完整回復流程回到原版本。

### 從 0.19.1 到 0.21.0

Server 第一次啟動時會自動遷移 schema：共五個只做新增的 revision（scheduled task 的新欄位與一個
index、session metadata 的 pull request 欄位），不改寫任何既有資料列。遷移是單向的，所以要先備份
（`scripts/upgrade.sh` 會做）。這條路徑已在兩個拋棄式環境演練過：

- 一份正式 0.19.1 資料庫的副本（3 個使用者、16 個 session、97 個 session 項目、4 個 host、
  16 個 agent），在 0.21.0 上各項數量完全不變，server 日誌沒有錯誤。
- 一個預先建好 admin、operator、第二個成員、一個暫停中的 automation 與一個已註冊 runner 的
  0.19.1 環境：換到 0.21.0 後三個帳號都能用原密碼登入；automation 每個欄位都不變、仍是暫停、
  從未執行，`session_mode` 為 "new"（每次執行都開新的 session，和以前一樣）。0.21.0 的 runner
  也為 operator 註冊了 host。

`OMNIGENT_FEATURES` 維持 `usage_page,harness_install`，兩個名稱仍然有效。pi 0.85.1 仍符合 0.84.2
的最低版本。0.21.0 的不相容變更（OpenCode 2.0、桌面版需要 macOS 13 以上）與本套件無關：runner
只提供 pi。

### 從 0.12.0 到 0.19.1

Server 第一次在舊資料庫上啟動時會自動遷移 schema，而且遷移是單向的，所以要先備份（
`scripts/upgrade.sh` 會做）。這條路徑已在拋棄式的環境演練過：含一個 admin、一個第二帳號與一個
session 的 0.12.0 資料庫，在 0.19.1 上全部完整接手（內建 agent 由 15 個變 17 個），server 日誌沒有
錯誤。Runner 映像為 omnigent 0.19.1 重建；managed terminal 需要 tmux >= 3.3，映像內是 3.5a。
`OMNIGENT_FEATURES` 維持 `usage_page,harness_install`，兩個名稱仍然有效。

## 備份與還原

```bash
scripts/backup.sh                     # -> ~/backups/omnigent/<時間戳>/
scripts/backup.sh --include-secrets   # 另外存資料庫、admin 與 operator 密碼（secrets.json，0600）
scripts/backup.sh --stop              # DB dump 與 volume 匯出之前先停止 writers，完成後恢復原先執行者
scripts/restore.sh ~/backups/omnigent/<時間戳> [--with-secrets]
```

備份內容是資料庫的 `pg_dump -Fc`、`omnigent-server-data` 匯出、private 模式下的
`omnigent-pi-data` 匯出，以及 env 與已安裝 units 的 checkpoint。`--stop` 會無條件停止兩個
writers（包括 activating / auto-restart），確認程序、待執行 job 與容器均已停止，完成後只恢復
原先執行或啟動中的服務。密碼使用附 checksum 的 JSON，保留空白、` #`、引號與換行。

`restore.sh` 在停止服務或刪除資料前，先驗證三個必要密碼、dump/archive checksum 與格式，
並要求已安裝 units/env 與 checkpoint 完全相符，包括舊映像 pin 與 Pi 模式。請先依
[完整回復流程](docs/mcp-upgrade-rollback.md#full-rollback)放回舊 units/env，再還原資料庫及 volumes。
完成後啟動舊服務與 health timer，才執行 smoke。設定正在排隊或套用時 restore 會拒絕開始；還原後設定頁顯示
備份裡保存的套用狀態（0.21.0-6 以前做的備份沒有保存，顯示為沒有上次套用）。可無損讀取舊式原始 `secrets.env`，但缺少 units
checkpoint metadata 的備份會被拒絕；含 unit drop-in 的安裝也需另行驗證的備份流程。
shared 模式的 `pi-agent-data` 屬於 pi-web 套件，這裡不備份也不還原。

## 解除安裝

```bash
scripts/uninstall.sh                   # 停止並移除單元；保留 volume、secret、映像、env 檔
scripts/uninstall.sh --purge           # 另外刪除 omnigent 的 volume、network 與 secret
scripts/uninstall.sh --purge-images    # 另外移除 localhost/woow-omnigent-runner:* 映像
```

`--purge` 是這些腳本刪除資料的唯一方式。它會先做一次完整備份，並要求輸入應用名稱確認
（`--yes` 可略過）。它永遠不會碰 `pi-agent-data`。

## 收斂手動編輯過的安裝

參考機器上的 omnigent 已經是 Quadlet——只是那些單元是手寫的，而且後來又被就地改過。
容器名稱、磁碟區（`omnigent-postgres-data`、`omnigent-server-data`）與網路（`omnigent`）都已經
是本 repo 宣告的那一組，所以**沒有東西需要遷移**：沒有舊容器要改名或 capture，也沒有資料需要用
別的名字沿用。因此本 repo 不提供 `migrate-legacy.sh`。那台主機需要的是**收斂**，而收斂就是
`scripts/install.sh`：`ql_install_files` 會在寫入我們的檔案前，先把同名的外來檔案備份一份；
`ql_apply_units` 只重啟檔案真的變了的單元。這正是 `Woow_podman_pi_agent_package` 在第二台主機
上走過的路——把手改過的 `pi-web.container` 重新指向 `%h`/`%t`，代價是 1.5 秒。

```bash
scripts/converge.sh --check      # 前置檢查 + 偏移報告 + install.sh --dry-run
scripts/converge.sh              # 備份、收編 secrets、install.sh、驗證、回報
scripts/converge.sh              # 再跑一次：「files changed : none」，零停機
scripts/converge.sh --status
scripts/converge.sh --rollback   # 放回先前的單元檔，用舊映像重新啟動
```

`scripts/converge.sh` 自己不安裝任何東西。它只是在那一次 `install.sh` 外面，補上操作者面對線上
服務時需要的證據：

**前置檢查寧可拒絕也不猜測。** 三個容器都必須存在、在執行中，且帶有
`PODMAN_SYSTEMD_UNIT=<名稱>.service`；其他情況都屬於「遷移」而被拒絕。兩個磁碟區都必須存在。
發布位址、連接埠、base URL、管理員帳號與 pi-state 模式，全部讀自執行中的容器，不用 repo 的預設值。

**逐檔的偏移報告，在任何重啟之前。** 它會列出手寫單元有、而本 repo 沒有的東西。沒有命中任何標記的
檔案會標成 *no named drift*，而不是「相同」：`install.sh` 比對的是位元組，仍可能因為報告叫不出名字的
差異（少了 `Label=`、鍵的順序不同）而重寫它。真正權威的清單是 `--check` 的 `[dry-run] would write`
輸出。在參考機器上，報告會列出：
浮動 tag（`postgres:16-alpine`、`omnigent-server:latest`、`woow-omnigent-runner:latest`）、
`AutoUpdate=local`、`Environment=POSTGRES_PASSWORD=…` 與內含密碼的 `DATABASE_URL`、缺少
`SuccessExitStatus=143`，以及把 `pi-agent-data` 寫成裸名稱而非 `.volume` 單元。

**收編 secrets——這一步不能跳過。** Postgres 角色的密碼是 `initdb` 在那個要被沿用的磁碟區上設定的：
只有存著**那個**密碼的 secret 才打得開它。`converge.sh` 從執行中的容器讀出來，直接 pipe 進
`podman secret create`——不經過 argv、journal 或 `set -x`。`install.sh` 在磁碟區存在但 secret 不存在
時會拒絕執行，這是刻意的；`converge.sh` 正是滿足那個拒絕條件的人。`OMNIGENT_ADMIN_PASSWORD` 也以
同樣方式收編，server 才能驗證既有 admin。`--check` 也會建立這兩個 secret——它們是從已在執行的東西推導出來的
附加式 podman secret，少了它們 `install.sh --dry-run` 什麼都渲染不出來，一個略過這步的 `--check`
等於什麼都沒驗證。它仍然不會動到任何單元檔、容器或服務。

**先備份，並附校驗碼。** `~/backups/omnigent/converge-<timestamp>/` 內含真正的 `pg_dump -Fc`
（對執行中的 PGDATA 做磁碟區匯出會是破碎的副本）、`pg_dumpall --roles-only`、兩個磁碟區的匯出、
每個即將被覆寫的單元檔副本、`podman inspect` 與 `precheck.txt`——全部列進 `SHA256SUMS`，權限
`0700`/`0600`。

**證明資料確實被沿用。** `.volume` 是**用名稱**沿用；唯有名稱仍指向同一個目錄，這才值得相信。
每個磁碟區的 `CreatedAt` 與掛載點 inode 都在事前記錄、事後比對。不符即判定收斂失敗並自動回復。

**量測停機時間。** 探測器每 100 毫秒從外部取樣 `/health`；重啟前最後一次成功到之後第一次成功之間
的間隔，就是回報的停機時間。

### `pi-agent-data` 不是我們的

在 `OMNIGENT_PI_STATE=shared` 之下，runner 掛載的是
[Woow_podman_pi_agent_package](https://github.com/WOOWTECH/Woow_podman_pi_agent_package) 的
`pi-agent-data`，而 `pi-web`（兩台主機上的線上服務）也掛載同一個磁碟區。本套件只**引用**那個磁碟區
單元，從不擁有它：不提供 `pi-agent-data.volume`、`install.sh` 不會把它納入安裝清單，這裡也沒有任何
程式會啟動、重啟、停止或移除 `pi-agent-data-volume.service` 或 `pi-web.service`。`converge.sh` 會在
事前事後記錄 `pi-web` 的容器 id 與 `StartedAt`，以及磁碟區的識別碼，任一改變就判定失敗——所以
「pi-web 沒被動到」是日誌裡的量測值，不是假設。`tests/converge-model.local.sh` 把這些全部釘住。

### 回復

`scripts/converge.sh --rollback` **僅回復 units** 並重啟服務；不會還原 PostgreSQL、artifacts、設定
或 cookie secret。MCP migration 後不能靠它降版，必須依[完整回復流程](docs/mcp-upgrade-rollback.md#full-rollback)
還原相配的資料備份與舊映像 digest。保留舊映像；浮動 tag 不能當作已驗證的回復 pin。

### 重跑是安全的，而且不會移動回復點

什麼都沒改變的收斂仍然會做一次新的備份（不論如何，一份 `pg_dump` 與磁碟區匯出都值得留著），但只有
真正替換過單元檔的那一次才會成為 `--rollback` 的目標。否則第二次、也就是文件要你做的那次 no-op
執行，會把儲存的收斂前單元悄悄換成已收斂的版本，毀掉唯一的退路。

### 之後

被收編的密碼原本就寫在舊單元檔裡——以明文存在磁碟上，也存在每一份備份裡。請用
`scripts/rotate-secrets.sh --all` 輪替，然後執行 `tests/smoke.sh`。

---

## 目錄結構

```
Containerfile.runner    python 3.12.14 + Node 22 + pi + omnigent + pi-code（base 版本固定）
VERSION                 <omnigent 版本>-<套件修訂>，即 runner 映像 tag
quadlet/                omnigent.network、omnigent-{postgres,server,pi}.volume、
                        omnigent-{postgres,server,runner}.container、render-vars
systemd/                omnigent-server-health.{service,timer}：30 秒健康狀態更新
config/                 omnigent.env.example
rootfs/usr/local/bin/   pi-code（HOME 重導 wrapper）、omnigent-runner-loop（開機流程與看門狗）、
                        omnigent-runner-login（以 refresh grant 登入）
scripts/                install、upgrade、uninstall、backup、restore、rotate-secrets、
                        render-args.sh；lib/quadlet-lib.sh（vendored，校驗和固定）
scripts/converge.sh     手動安裝的 Quadlet 主機 → 本 repo 的單元：前置檢查、備份、收編 secret、
                        沿用證明、量測停機、--rollback
scripts/converge-lib.sh 它與 tests/ 共用的偏移、備份、還原與停機量測輔助函式
tests/                  dryrun.sh（+ dryrun.local.sh、fixtures/）、smoke.sh、
                        smoke-{container,pi-integration,runner-dialin}.sh、e2e/（Playwright）
tests/runner-login.sh   以假的認證伺服器與假的 CLI 指令測 runner 的登入工具與看門狗
                        （不需容器、不需安裝 omnigent）
tests/converge-model.sh 以 shim 驅動：偏移偵測、備份往返、停機量測，以及定義「收斂完成」的性質
                        ——第二次執行什麼都不會變
tests/shims/            podman 與 systemctl 測試替身（不會建立任何容器）
```

## 驗證部署

```bash
tests/dryrun.sh                    # 渲染並檢查單元；不啟動容器
tests/runner-login.sh              # runner 的登入與看門狗，用替身測；不啟動容器
tests/smoke.sh                     # 單元、健康、只聽 loopback、admin 登入、runner 註冊
bash tests/smoke-container.sh      # 三個容器都在、/health、pg_isready
bash tests/smoke-pi-integration.sh # pi 版本、pi-code wrapper、/data/pi-agent、OMNIGENT_PI_PATH
bash tests/smoke-runner-dialin.sh  # runner 能透過私有網路連到 server
```

`tests/e2e/` 是 Web UI 的 Playwright 測試，需要環境變數 `OMNIGENT_BASE_URL` 與
`OMNIGENT_ADMIN_PASSWORD`，本身不含任何憑證。

## 日常操作

```bash
podman ps --format '{{.Names}}\t{{.Status}}'
journalctl --user -u omnigent-server -f
podman logs -f omnigent-runner                 # 登入、host 註冊、harness 活動
systemctl --user restart omnigent-server       # runner 會透過 Requires= 一起重啟
```

## 安全性

- 預設 **只發布在 loopback**；對外門面是本機的 tailnet 或 tunnel。
- **Postgres 永不對外 publish**，只在私有 omnigent 網路上可達。
- **映像固定**：server 與 Postgres 以 tag 加 digest 引用，runner 的基底映像以 tag 引用。
- repo、單元檔與 journal 中 **沒有明碼憑證**（見 Secrets）。
- **`OMNIGENT_AUTH_ENABLED=1`**：內建帳號流程。任何超出本機可達的部署都不要設成 `0`。
- **首次開機**：server 在接受請求前預先建立 admin，關閉未驗證的 `/auth/setup` 空窗；runner 只拿非管理員的操作帳號密碼。
- **Linux capabilities**：server 與 runner 全部移除；Postgres 只保留 entrypoint 需要的
  `CHOWN`、`DAC_OVERRIDE`、`FOWNER`、`SETGID` 與 `SETUID`。
- **分享與授權**：公開分享關閉，除非管理員在設定 → 分享打開；refresh grant 在核准後 365 天到期，
  和 WOOW PaaS server 相同。
- runner 使用 **UserNS keep-id**，讓 volume 上 pi 的檔案維持主機使用者所有。

## 相關套件

- [`Woow_podman_pi_agent_package`](https://github.com/WOOWTECH/Woow_podman_pi_agent_package) — pi-web；shared 模式所用 `pi-agent-data` volume 的擁有者
- [`Woow_podman_code_server_package`](https://github.com/WOOWTECH/Woow_podman_code_server_package) — code-server，使用相同的 `pi-code` wrapper
- [`Woow_podman_opendesign`](https://github.com/WOOWTECH/Woow_podman_opendesign) — OpenDesign
- [Omnigent（上游）](https://github.com/omnigent-ai/omnigent) — Apache 2.0 meta-harness

## 授權

MIT
