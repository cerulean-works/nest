# Console glossary (English → 繁體中文)

Taiwan usage throughout (專案, 平台, 執行, 帳號), never the Mainland variants (项目, 账号, 运行). Product
nouns that are also API terms always get the translation below, in every message, so a reader can
match the Console with the docs, the CLI and error codes.

General computing terms follow the 台閩（繁體） column of the
[台閩與中國大陸的計算機術語/用語對照表](https://hackmd.io/@SeanPeng/B1psY1s6K), never its Mainland
column. Where it lists several forms, the one below is the Console's and is used everywhere. A term
the table doesn't list follows this glossary.

## Product and API terms (fixed)

| English                             | 繁體中文                        | Notes                                                 |
| ----------------------------------- | ------------------------------- | ----------------------------------------------------- |
| Console                             | 主控台                          | Nest's web Console                                    |
| Project                             | 專案                            | A Nest Project (tenancy), not a source project        |
| Platform                            | 平台                            | An HPC Platform                                       |
| Execution, run                      | 執行                            | One run: 這次執行, 執行 ID                            |
| Executions (the list and its page)  | 執行紀錄                        | Navigation, page title, empty and filtered list       |
| Execution Registry                  | 執行紀錄庫                      |                                                       |
| Run archive                         | 執行封存                        | Where finished runs' logs and results are kept        |
| Attempt                             | 嘗試                            | "Attempt 2" → 第 2 次嘗試                             |
| GPU-hours                           | GPU 小時                        |                                                       |
| GPU usage                           | GPU 用量                        |                                                       |
| Usage limits                        | 用量上限                        |                                                       |
| Owner / Admin / Member / Viewer     | 擁有者 / 管理員 / 成員 / 檢視者 | Project roles                                         |
| Platform administrator              | 平台管理員                      |                                                       |
| Operator                            | 維運人員                        | Whoever runs the deployment                           |
| Account (a person's Nest account)   | 帳號                            |                                                       |
| Slurm account                       | Slurm 帳號                      |                                                       |
| Session                             | 工作階段                        | A sign-in session                                     |
| Sign in / Sign out                  | 登入 / 登出                     |                                                       |
| Invitation                          | 邀請                            |                                                       |
| CI access                           | CI 存取                         |                                                       |
| API token                           | API 權杖                        |                                                       |
| Job (Slurm), batch job              | 作業, 批次作業                  |                                                       |
| Submit, submitter                   | 提交, 提交者                    |                                                       |
| Accepted (by Nest)                  | 受理                            | The time Nest accepted a run: 受理時間                |
| Environment build                   | 環境建置                        |                                                       |
| Cache hit                           | 快取命中                        |                                                       |
| Runtime                             | 執行環境                        | "Environment and runtime" → 執行環境 alone            |
| Runtime image                       | 執行環境映像檔                  |                                                       |
| Blocking call (`.remote()`)         | 阻塞式呼叫                      |                                                       |
| Detached call (`.submit()`)         | 背景呼叫                        |                                                       |
| Worker log                          | Worker 記錄檔                   | "Worker" stays as written: it names Nest's worker job |
| Log                                 | 記錄檔                          |                                                       |
| Output / Result                     | 輸出 / 結果                     |                                                       |
| Function                            | 函式                            |                                                       |
| Exit code                           | 結束代碼                        |                                                       |
| Accounting (Slurm's `sacct` record) | 資源使用紀錄                    |                                                       |
| Walltime                            | 時間上限                        |                                                       |
| Secret                              | 機密                            |                                                       |

## General computing terms

| English              | 繁體中文        | Notes                                                   |
| -------------------- | --------------- | ------------------------------------------------------- |
| Access               | 存取            |                                                         |
| Authentication       | 驗證            |                                                         |
| Authorize            | 授權            |                                                         |
| Click / Double-click | 按一下 / 按兩下 | The table's 點一下 is Tap                               |
| Configuration        | 設定            |                                                         |
| Create               | 建立            |                                                         |
| Default              | 預設            |                                                         |
| Dialog               | 對話方塊        |                                                         |
| Enable / Disable     | 啟用 / 停用     |                                                         |
| Filter (a list)      | 篩選            | The table only has the noun 過濾器 (a filter component) |
| Link                 | 連結            |                                                         |
| Menu                 | 選單            |                                                         |
| Refresh              | 重新整理        |                                                         |
| Revoke               | 撤銷            |                                                         |
| Settings             | 設定            |                                                         |
| Storage              | 存放區          |                                                         |
| Tag                  | 標記            | A Git tag: 標記 {tag}                                   |
| Token                | 權杖            | API token → API 權杖                                    |

## More Console terms

| English                              | 繁體中文                  | Notes                                       |
| ------------------------------------ | ------------------------- | ------------------------------------------- |
| Approve / approver                   | 核准 / 核准者             |                                             |
| Reject / Decline (an invitation)     | 拒絕 / 婉拒               |                                             |
| Withdraw (a request)                 | 撤回                      |                                             |
| Request (CI access)                  | 申請                      |                                             |
| Grant (verb) / a grant               | 授予 / 授權               | 授予平台; 平台授權                          |
| Ceiling (a Platform's)               | 最高上限                  | Kept apart from a limit, 上限               |
| Audit log                            | 稽核紀錄                  | 安全稽核紀錄 for the security audit log     |
| Support access / join as support     | 支援存取 / 以支援身分加入 |                                             |
| Service role                         | 服務角色                  |                                             |
| Active / Disabled / Deleted (a user) | 啟用中 / 已停用 / 已刪除  |                                             |
| Organization                         | 組織                      |                                             |
| Transfer (ownership)                 | 移轉                      | 移轉擁有權                                  |
| Expired / Expires                    | 已過期 / 到期時間         |                                             |
| Last active / Last used              | 上次活動 / 上次使用       |                                             |
| Pending (a request, an invitation)   | 待處理                    |                                             |
| Pending (a run or step not started)  | 等待中                    | A Slurm job waiting for resources is 排隊中 |
| Resend                               | 重新寄送                  |                                             |
| Rotate (a token)                     | 輪替                      |                                             |
| Repository                           | 儲存庫                    |                                             |
| Workflow                             | 工作流程                  | GitHub Actions workflows                    |
| Service principal / trust policy     | 服務主體 / 信任原則       |                                             |
| Capability                           | 權限                      |                                             |
| Branch / fork                        | 分支 / 分叉儲存庫         |                                             |
| Release (GitHub event)               | 發行版本                  | From the table                              |
| Commit (Git)                         | 提交                      | From the table; the build it names is 版本  |
| Pull request                         | pull request              | Kept as written: GitHub's event name        |
| Hosted / pilot                       | 代管 / 試辦               |                                             |
| Gateway                              | 閘道器                    | From the table                              |
| Replica / heartbeat                  | 副本 / 活動訊號           | Controller replicas                         |
| Register (an account)                | 註冊                      | From the table                              |
| Data                                 | 資料                      | From the table                              |
| Export                               | 匯出                      | From the table                              |
| Hash                                 | 雜湊值                    | From the table (雜湊)                       |
| GPU type                             | GPU 型號                  |                                             |
| Attempts / Not counted               | 嘗試次數 / 未計入         | GPU usage columns                           |
| Jobs in flight                       | 進行中的作業              |                                             |
| Range / Custom                       | 期間 / 自訂               |                                             |
| Terminal                             | 終端機                    |                                             |
| Optional                             | 選用                      |                                             |

## States

| English          | 繁體中文   |
| ---------------- | ---------- |
| Preparing        | 準備中     |
| Queued           | 排隊中     |
| Running          | 執行中     |
| Succeeded        | 成功       |
| Failed           | 失敗       |
| Cancelled        | 已取消     |
| Unknown          | 未知       |
| cancel requested | 已要求取消 |

## Kept as written

Nest, Slurm, Controller, Provider, SDK, CLI, HPC, CI, GPU, CPU, ID, API, Python, Google, GitHub,
`sbatch`, `scancel`, rank, traceback, and every command, path, flag, code and identifier. A language's
own name is always written in that language (English, 繁體中文).

## Style

- Full-width punctuation in Chinese text (，。：；（）「」), half-width around code and numbers.
- A space between Chinese and Latin text or numbers: 「3 個 GPU」, 「Slurm 作業」.
- Address the reader as 你, not 您, matching the English's plain second person.
- Units: 秒, 分, 小時, 天; byte sizes stay B, KiB, MiB, GiB, and
  a package download's stay kB, MB, GB, as the CLI gives them.
