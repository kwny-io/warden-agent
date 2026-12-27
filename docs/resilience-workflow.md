# Warden 第五阶段运维指南

本轮面向本地 SQLite 账库，覆盖多进程争写、进程中断后的任务恢复，以及管理员把一致快照移交到另一台机器的流程。实测证据见[第五阶段联合验收](resilience-acceptance.md)。原有[工资审批](payroll-workflow.md)、[双人月结](ledger-workflow.md)和[持续审计](monitor-workflow.md)共用这些能力。

## 先确定部署范围

- 每个在线账库只有一台主机负责写入。各业务进程使用主机本地磁盘上的同一数据库。不要将在线库置于 SMB、NAS 或云盘同步目录供多机直接写入。
- `finance-ops` 面向持有数据库文件权限的本机管理员，覆盖整个库中的所有账套。操作系统须限制源库、目标库、快照和暂存目录的读写。普通业务入口仍需个人凭据。快照是明文数据库，可能含工资和待交付正文，按原账库同等级保护。凭据文件另行保管和迁移。
- 旧账库默认沿用日志模式。业务事务采用 `BEGIN IMMEDIATE`，同步级别至少为 `FULL`。建立连接、抢占写锁及提交共用默认 10 秒等待预算。等待从 2 毫秒开始，单次最多 25 毫秒。提交遇锁只重试同一个提交，业务体仅执行一次。其他业务故障回滚后返回。这个预算不限制账务计算或磁盘操作耗时。
- WAL 可在本机维护窗口显式启用。它仍然只允许一个写事务。切换前保留经验证的快照并暂停写入。性能基线按实际账量、磁盘和并发人数复测。持续争锁时应限制写入并发、缩短事务或评估服务端数据库。
- 操作成功返回 0，校验失败或文件冲突返回 2。若错误明确显示“业务已提交”，先查询待交付队列，不要再次提交业务。遇到通信中断或结果不明时，先查批次、凭证号、操作日志和交付状态。

## 一次完整的模拟演练

在项目根目录用 PowerShell 执行。每次演练新建两个临时目录，调用实际命令行建立模拟工资、审批、核对回单、生成两张凭证、备份、还原并复算。下方从源端复制一份测试凭据仅为同机演练方便。实际迁移请使用独立的受控凭据交接渠道。

```powershell
$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONDONTWRITEBYTECODE = "1"
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$warden = (Resolve-Path ".\.venv\Scripts\warden.exe").Path
$ex = (Resolve-Path ".\src\warden_agent\finance\examples").Path
$root = Join-Path ([IO.Path]::GetTempPath()) ("warden-dr-" + [guid]::NewGuid().ToString("N"))
$a = "$root\源端"
$b = "$root\接收端"
New-Item -ItemType Directory -Path $a,$b | Out-Null
$book = "审计演示"
$base = @("--db", "$a\live.db", "--book", $book)
& $warden payroll @base init --keys "$a\keys" --maker 制单甲 --reviewer 复核乙 --auditor 审计丙 | Out-Null
if ($LASTEXITCODE) { throw "初始化失败" }
$mode = & $warden finance-ops --db "$a\live.db" enable-wal | ConvertFrom-Json
if ($LASTEXITCODE -or $mode.日志模式 -ne "wal") { throw "启用 WAL 失败" }
$draft = & $warden payroll @base submit --key "$a\keys\maker.key" --month 2026-09 --payroll "$ex\payroll_ready.csv" | ConvertFrom-Json
if ($LASTEXITCODE -or !$draft.新建) { throw "工资提交失败" }
$review = @("--key", "$a\keys\reviewer.key", "--batch", $draft.批次)
& $warden payroll @base approve @review | Out-Null
if ($LASTEXITCODE) { throw "审批失败" }
& $warden payroll @base reconcile @review --receipts "$ex\payroll_receipts.csv" | Out-Null
if ($LASTEXITCODE) { throw "对账失败" }
$entry = & $warden ledger @base --key "$a\keys\maker.key" post-payroll --batch $draft.批次 --date 2026-09-30 | ConvertFrom-Json
if ($LASTEXITCODE -or $entry.新增凭证数 -ne 2) { throw "工资入账失败" }
$raw = & $warden finance-ops --db "$a\live.db" snapshot --output "$a\copy.db"
if ($LASTEXITCODE) { throw "快照失败" }
$receipt = "$root\独立清单.json"
$raw | Set-Content -LiteralPath $receipt -Encoding utf8
$info = $raw | ConvertFrom-Json
if ($LASTEXITCODE -or $info.checks.凭证数 -ne 2) { throw "快照失败" }
$info | ConvertTo-Json -Depth 4
Copy-Item -LiteralPath "$a\copy.db" -Destination "$b\received.db"
Push-Location -LiteralPath $b
try {
    $target = "$b\restored.db"
    $fresh = & $warden finance-ops --db $target restore --source "$b\received.db" --sha256 $info.sha256 --manifest $receipt --max-age-minutes 60 | ConvertFrom-Json
    if ($LASTEXITCODE -or !$fresh.manifest_verified -or $fresh.sha256 -ne $info.sha256) { throw "恢复失败" }
    $check = & $warden finance-ops --db $target check | ConvertFrom-Json
    if ($LASTEXITCODE -or $check.工资批次 -ne 1 -or $check.凭证数 -ne 2) { throw "恢复后数据不符" }
    if (Get-ChildItem -Path $b -Filter "*.key") { throw "快照不应携带凭据" }
    Copy-Item -LiteralPath "$a\keys\maker.key" -Destination "$b\maker.key"
    $dest = @("--db", $target, "--book", $book)
    $replay = & $warden payroll @dest replay --key "$b\maker.key" --batch $draft.批次 | ConvertFrom-Json
    if ($LASTEXITCODE -or $replay.历史校验 -ne "重算一致") { throw "历史重算失败" }
    $again = & $warden ledger @dest --key "$b\maker.key" post-payroll --batch $draft.批次 --date 2026-09-30 | ConvertFrom-Json
    if ($LASTEXITCODE -or $again.新增凭证数 -ne 0 -or $again.凭证集摘要 -ne $entry.凭证集摘要) { throw "恢复后重复入账或凭证改变" }
    $check | ConvertTo-Json
    "历史工资重算一致，恢复后重复提交新增 0 张，凭证集摘要一致"
} finally {
    Pop-Location
}
```

恢复目标采用普通回滚日志，独立于原主机 WAL 文件。需要 WAL 时在目标机重新启用。演练输出保存在 `$root`，含模拟工资和模拟凭据。

## 生产操作步骤

以下变量均由当班管理员按本机受控目录设置。用 `$warden` 指定本机的 `warden.exe`。源库路径为 `$live`，新快照路径为 `$newImage`。

### 1. 主机检查与在线快照

```powershell
& $warden finance-ops --db $live check
if ($LASTEXITCODE) { throw "先排查账库校验错误" }
$raw = & $warden finance-ops --db $live snapshot --output $newImage
if ($LASTEXITCODE) { throw "不得发布失败的快照" }
# $receipt 是本次清单的全新路径，与备份文件分开保管。
$raw | Out-File -LiteralPath $receipt -Encoding utf8 -NoClobber
$raw | ConvertFrom-Json | Select-Object sha256, started_utc, completed_utc, checks
```

`check` 在已有库上开启只读查询事务，允许 SQLite 恢复中断产生的热日志。它不补建业务表，也不自动补交旧文件。检查包括 SQLite 结构、外键、岗位清单、历史工资重算、规则摘要、回单、凭证来源、科目、月结、风险事件和待交付数据。表内摘要不能独立证明整库没有被回滚。

`snapshot` 使用 SQLite 在线备份取得一致快照，暂存后验证、同步并发布到全新路径。不要手工只复制正在使用的主库文件，也不要手工删除在线库的 `-wal`、`-shm` 或 `-journal` 文件。快照返回开始和完成时间、文件大小、SHA256 与各项业务计数。保留完整清单，并通过独立渠道保管原始摘要。接收端不应从收到的文件重新计算一个摘要当作可信输入。

按可容忍的数据丢失时间安排快照频率、异地传输和轮换。每次确认异地快照可还原，再按保留策略处理旧副本。当前命令没有部署定时备份、异地传输或自动切换。最近一次完整且可验证的异地副本决定恢复起点。

### 2. 异机还原与交接

1. 计划切换时先暂停写入，完成最后一次快照并保留原库。故障接管时先隔离原主机和旧写入入口，防止两个副本同时接收业务。
2. 接收端使用兼容的 Warden 版本，在可信本地目录接收快照文件。用 `$received` 指定收到的文件，`$expected` 指定独立保管的原摘要，`$freshDb` 必须是未占用的新路径。不要沿用原机的绝对导出路径。
3. 将独立保管的原始快照清单放在 `$receipt`。按已约定的恢复点目标设置正整数分钟数 `$maxAgeMinutes`。上面演练用的 60 分钟仅是样例。执行以下命令并将 `checks` 与原始清单逐项核对。目标已存在、目标有遗留旁文件、输入摘要不符、SQLite 或账务证据不符都会中止。禁止用强制覆盖方式跳过验证。

```powershell
$restored = & $warden finance-ops --db $freshDb restore --source $received --sha256 $expected --manifest $receipt --max-age-minutes $maxAgeMinutes | ConvertFrom-Json
if ($LASTEXITCODE -or !$restored.manifest_verified) { throw "恢复失败，保持原主机隔离并保留证据" }
$restored.checks
& $warden finance-ops --db $freshDb check
if ($LASTEXITCODE) { throw "暂停开放写入" }
```

   `--manifest` 和 `--max-age-minutes` 必须成对使用。启用后，目标文件发布前要验证原始快照开始时刻、结束时刻、允许的最大年龄、独立摘要、字节数和业务汇总。以快照开始时间计算年龄，源机与接收端应先校准时钟。不要把恢复操作的回执当作原始清单。只传 `--sha256` 时沿用首轮恢复方式，不检查恢复点年龄。两种方式都不会从清单读取目标路径。清单和摘要的可信性依赖独立保管，时限校验不能代替来源鉴别。

4. 独立恢复各岗位凭据，核实账号归属。先由授权人员核对最后一笔业务、工资重算、回单和已结月份，检查未交付任务。对快照之后的业务逐笔与外部回单及原始单据核实，避免重复付款或漏记。保留接管时间和差异清单。
5. 验证完成后只开放新主机写入。若已在新机发生写入，原机不得直接恢复服务。回切也要重新停写、取快照、还原到新路径并核实增量。

### 3. 中断后补交文件

如同一工资批次仍有未完成任务，换文件名也不能重新发起。查询结果的“可补交”和“原因”来自当前状态，执行补交时会在新事务内再次核验。工资 JSON、月报和现金流 HTML 先随业务事务保存交付任务，提交后再次核验身份，在目标目录写私有临时文件并同步。发布采用不覆盖方式，核对摘要后才登记完成、清除队列正文。逻辑清除不等于抹除历史备份及数据库日志。

```powershell
$access = @("ledger", "--db", $freshDb, "--book", $book, "--key", $personalKey)
& $warden @access pending-exports
# 核实原任务、文件摘要、实际交付情况后再指定任务编号及接收端本地路径。
& $warden @access retry-export --id $jobId --output $localOutput
if ($LASTEXITCODE) { throw "补交未完成，保留原文件并核对任务" }
& $warden @access pending-exports
```

| 中断时点 | 恢复动作 |
| --- | --- |
| 提交前 | 重新打开并先执行 `check`，核对原业务是否存在。未提交的审批、入账及导出任务应一起回滚 |
| 业务已提交，文件未发布 | 由原账套、原角色、原操作人查看本人队列并明确指定本机目标补交 |
| 已发布，确认事务未提交 | 先对照已有文件摘要，优先指定相同路径。相同内容可以确认，不同内容或链接会被拒绝 |
| 工资被新版本替代、规则失效或已进入对账 | 旧工资任务不能补交，交由审批人核对历史记录，不要绕过审批或再次付款 |
| 进程异常终止后残留暂存文件 | 先确认无活动任务并保留证据。暂存文件可能含敏感正文，不得用于发放或直接当作可用快照 |

文件交付只负责导出本地文件，不执行银行付款。对已经发送给外部系统的文件，另行核实接收状态。

## 负载与实机验收

```powershell
.\.venv\Scripts\python.exe -B scripts/finance_stress.py --workers 8 --rounds 16
.\.venv\Scripts\python.exe -B scripts/finance_stress.py --workers 8 --rounds 16 --wal
.\.venv\Scripts\python.exe -B scripts/finance_stress.py --workers 12 --rounds 16 --wal
```

脚本只使用临时模拟账库，不接收现网库路径。验收前由业务方定义峰值并发、可接受响应时间、恢复时间目标和可丢失数据时间。用真实部署配置和脱敏数据重复运行，记录等待超时、吞吐量、P95、最大耗时、最后可恢复业务时间及重新开放业务时间。物理断电与双机接管只能在获准的隔离测试设备上验证，保留原库和独立备份。
