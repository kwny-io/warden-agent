# Warden 本地账套、工资凭证与双人月结

`warden ledger` 与 [工资审批](payroll-workflow.md) 共用本地 SQLite 账库及个人凭据。第一次通过身份校验后，在事务内补建凭证、锁定期间和审计表。旧工资批次可以保留。已有试点库升级前，建议先用 `warden backup` 备份到新文件。

`ledger import` 和 `ledger post-payroll` 会将数据写入指定本地账库。`ledger close` 会锁定截至选定月份的期间。当前没有反结账功能。下列演练新建临时模拟库，不操作现有账库、不连接大模型或银行。

每次新增手工、工资或 ERP 凭证还会在同一事务内筛查重复交易和异常费用，补录历史凭证会更新后续月份。仅发现风险线索不会阻止月结。ERP 导入、复核反馈及预测命令见[第四阶段使用指南](monitor-workflow.md)和[验收记录](monitor-acceptance.md)。

## 从空账套跑一次

在仓库根目录的 PowerShell 中执行。只有本地演示才由同一终端使用全部模拟凭据。实际岗位需将三份凭据分开保管，数据库、原始文件和导出报表均需设置操作系统访问权限。

```powershell
$warden = ".\.venv\Scripts\warden.exe"
$ex = ".\src\warden_agent\finance\examples"
$dir = Join-Path ([IO.Path]::GetTempPath()) ("warden-ledger-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $dir | Out-Null
$base = @("--db", "$dir\演示.db", "--book", "演示")
$maker = "$dir\keys\maker.key"
$reviewer = "$dir\keys\reviewer.key"
$auditor = "$dir\keys\auditor.key"
$ma = @("ledger") + $base + @("--key", $maker)
$rv = @("ledger") + $base + @("--key", $reviewer)
$au = @("ledger") + $base + @("--key", $auditor)
$month = "2026-09"
& $warden payroll @base init --keys "$dir\keys" --maker 制单甲 --reviewer 复核乙 --auditor 审计丙

# 提交工资、复核、核对独立回单。每一步请先核查上一步的输出。
$submission = & $warden payroll @base submit --key $maker --month $month --payroll "$ex\payroll_ready.csv" | ConvertFrom-Json
$id = $submission.批次
& $warden payroll @base replay --key $reviewer --batch $id
& $warden payroll @base approve --key $reviewer --batch $id
& $warden payroll @base reconcile --key $reviewer --batch $id --receipts "$ex\payroll_receipts.csv"

# 本地工资凭证和其他凭证
& $warden @ma post-payroll --batch $id --date 2026-09-30
& $warden @ma import --journal "$ex\journal_month.csv"
& $warden @ma request-close --month $month

# 复核人逐张检查。保留所见版本的凭证集摘要。
$review = & $warden @rv review --month $month | ConvertFrom-Json
$review.凭证明细 | ConvertTo-Json -Depth 8
$review.月结状态
```

待复核人核实明细、日期和所属账套，且状态为 `requested` 后再执行下一段。若凭证发生变化，必须重新申请并复核新版本。

```powershell
& $warden @rv close --month $month --digest $review.凭证集摘要
& $warden @au report --month $month --html "$dir\月报.html"
& $warden @au audit --month $month
```

示例中有 4 张凭证，当月借贷各 86,161.00 元。月报中收入 42,680.50 元，费用 22,580.50 元，收支差额 20,100.00 元。HTML 是可离线打开的静态快照，手机上可在表格内横向滚动。若仅需 JSON，省略 `--html`。已存在的文件不会被覆盖。

## 规则及权限

| 操作 | 角色 | 约束 |
| --- | --- | --- |
| `payroll replay` | 制单人、复核人 | 使用快照的算法、计薪行和当时上限重算，逐项比对，不复活旧审批。历史重算一致仍可能有业务异常 |
| `ledger import` | 制单人 | 只接受[同月凭证 CSV](../src/warden_agent/finance/examples/journal_month.csv) 或单张凭证表 XLSX。任一凭证不平则整批回滚 |
| `ledger post-payroll` | 制单人 | 当前有效批次须审批通过，回单独立核对通过。两张工资凭证同时成功或一起回滚 |
| `ledger review` | 制单人、复核人 | 查看当月逐张借贷与版本摘要。工资分录仅汇总到科目 |
| `ledger request-close` | 制单人 | 当月有凭证，已提交的工资均完成对账和入账，早期有业务的月份已结清 |
| `ledger close` | 复核人 | 不允许申请人自批。摘要须与复核版本一致。成功即锁定该账套截至当月的期间，包括以前的空月 |
| `ledger report` | 三个角色 | 查看汇总和最近几个活动月。累计按借正贷负，月报中不返回员工、回单或个人工资明细 |
| `ledger audit` | 复核人、审计员 | 查看指定月份操作人、顺序、摘要与时间。查询会留痕 |

- 命令退出码 0 表示操作成功，2 表示权限、状态、数据或读写失败。`payroll submit` 和 `payroll reconcile` 还会用 3 表示有待复核项。
- 手工凭证表每行含日期、凭证号、科目、类别、借方、贷方，金额为人民币元，最多两位小数。每张凭证至少包含两个科目、同号同日、逐张平衡。每个账套的同名科目类别须保持一致。凭证按账套、月份、凭证号去重，开放月份原样重试不会增加记录。已结月拒绝重复写入。改号重传不能自动判定为同一业务。保留原始单据以核实摘要和银行流水，手工凭证只存日期、编号、科目、类别与借贷金额。
- `PAY-` 前缀、工资费用和应付职工薪酬留给工资流程。模拟模板用同一工资月份的指定日期，先计提应发，再分配到银行净实发和四类代扣负债。工资个税等金额沿用输入。不支持跨月发薪模板、个人分账、实际银行支付或自动同步 ERP。
- 月结以本地凭证集合为范围，不执行损益结转、冲销或法定报表编制。报表不含外部期初余额。凭证和日志的同库摘要可以检查部分删改，无法独立证明数据库整体未被回滚。凭据持有者具有相应角色权限，数据库和看板为明文，限可信本地试点。
