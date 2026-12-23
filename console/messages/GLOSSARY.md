# Console glossary (English → 繁體中文)

Taiwan usage throughout (專案, 平台, 執行, 帳號), never the Mainland variants (项目, 账号, 运行). Product
nouns that are also API terms always get the translation below, in every message, so a reader can
match the Console with the docs, the CLI and error codes.

## Product and API terms (fixed)

| English                             | 繁體中文                        | Notes                                                 |
| ----------------------------------- | ------------------------------- | ----------------------------------------------------- |
| Console                             | 主控台                          | Nest's web Console                                    |
| Project                             | 專案                            | A Nest Project (tenancy), not a source project        |
| Platform                            | 平台                            | An HPC Platform                                       |
| Execution, run                      | 執行                            | "this run" → 這次執行; the Executions page → 執行     |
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
| Runtime image                       | 執行階段映像檔                  |                                                       |
| Worker log                          | Worker 記錄檔                   | "Worker" stays as written: it names Nest's worker job |
| Log                                 | 記錄檔                          |                                                       |
| Output / Result                     | 輸出 / 結果                     |                                                       |
| Function                            | 函式                            |                                                       |
| Exit code                           | 結束代碼                        |                                                       |
| Accounting (Slurm's `sacct` record) | 帳務紀錄                        |                                                       |
| Walltime                            | 時間上限                        |                                                       |
| Secret                              | 機密                            |                                                       |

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
- Units: 秒, 分, 小時, 天; byte sizes stay B, KiB, MiB, GiB.
