# Warden 离线工资审批与银行回单核对

`warden payroll` 在本机保存工资批次、规则、审批与回单核对结果，使用独立的 SQLite 库。无需启动 HTTP 服务、配置大模型或访问网络。程序只生成 JSON 工资明细和核对报告，不会登录银行、付款或记账。

原来的 [`warden finance`](finance.md) 可继续试算任意本地工资表。它不访问这里的账套，也不能产生本流程的审批记录。原始文件的读写权限必须由操作系统管理。

对账通过后，可以在同一账套内[复算历史工资、生成两张工资凭证并双人月结](ledger-workflow.md)。入账和锁定期间均需单独执行。现有工资命令不会自动入账。

## 用模拟数据验证

在仓库根目录打开 PowerShell，使用已有的项目虚拟环境。下例每次都在临时目录新建一个模拟账套，三份模拟凭据仅用于在同一台机器上演示不同角色。实际部署须分人保管。

```powershell
$warden = ".\.venv\Scripts\warden.exe"
$ex = ".\src\warden_agent\finance\examples"
$dir = Join-Path ([System.IO.Path]::GetTempPath()) ("warden-pay-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $dir | Out-Null
$base = @("payroll", "--db", "$dir\工资.db", "--book", "演示")
$maker = "$dir\keys\maker.key"
$reviewer = "$dir\keys\reviewer.key"
$auditor = "$dir\keys\auditor.key"

& $warden @base init --keys "$dir\keys" --maker 甲 --reviewer 乙 --auditor 丙
& $warden @base rule --key $reviewer --month 2026-09 --limit 8000
$submission = & $warden @base submit --key $maker --month 2026-09 --payroll "$ex\payroll_ready.csv" | ConvertFrom-Json
$id = $submission.批次
& $warden @base view --key $reviewer --batch $id
& $warden @base approve --key $reviewer --batch $id
& $warden @base export --key $reviewer --batch $id --output "$dir\模拟工资.json"

# 第一次故意使用有差异的回单，退出码应为 3。
& $warden @base reconcile --key $reviewer --batch $id --receipts "$ex\payroll_offsets.csv"
$LASTEXITCODE
# 确认并更正模拟回单后重新核对，退出码应为 0。两次结果都保留。
& $warden @base reconcile --key $reviewer --batch $id --receipts "$ex\payroll_receipts.csv"
& $warden @base view --key $maker --batch $id
& $warden @base audit --key $auditor
```

工资试算实发合计与第一份回单的合计均为 18,360.00 元。E002 比试算少 50.00 元，E003 多 50.00 元。第二份回单逐人相符，状态才变为「通过」。可以用归档的文件摘要复核导出内容。

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath "$dir\模拟工资.json"
```

## 角色与状态

| 身份 | 允许的命令 | 限制 |
| --- | --- | --- |
| 可信初始化人员 | `init` | 新建账套与凭据目录，禁止同名人员兼任，不能重新初始化已有账套 |
| 制单人 | `submit`、`view` | 不能审批、设置上限、导出或银行对账 |
| 复核人 | `rule`、`view`、`approve`、`export`、`reconcile`、`audit` | 必须是当前有效版本，审批和正式导出时不允许有待复核问题 |
| 审计员 | `audit` | 仅查看账套操作元数据、问题数和摘要 |

- `submit` 接受单一工资月份的 [CSV](../src/warden_agent/finance/examples/payroll_ready.csv) 或含工资表的 XLSX。工资字段与舍入规则见[财务说明](finance.md)。个税和个人社保等来自输入。负实发、表内已发差异和超上限都需要复核。
- 上限以人民币元输入，精确到分。无规则时不设上限，存在规则时取当月已经生效的最新一条。一个账套一个生效月份只能设置一次。超限或表内差异需核实并更正来源，系统没有强制放行开关。
- 每月只保留一个当前版本，历史批次可凭编号查看。相同规范化输入和规则重试返回同一编号。改动后重新提交生成新修订，旧审批不能再导出。规则回溯生效会使受影响批次失效，需重新提交审批。对账通过后本月工资锁定，首版不支持冲销重开。
- `reconcile` 使用独立 [UTF-8 CSV](../src/warden_agent/finance/examples/payroll_receipts.csv)，列为「月份、工号、流水号、金额」。月份是工资所属月，编号须保留前导零，金额为正数。要求一人一笔，缺行、多出、拆分、重复流水、跨月及差异均需复核。核对依据为试算实发，与工资表中的已发金额独立。成功核对的流水号在该账套内不可跨批次重复使用。
- 复核时请查看 `当前有效`、`审批状态`、`对账状态` 和 `待复核项数`。已审批并不证明已发放。进入银行对账后停止正式导出。核对差异可通过更正回单再次核对，最近一次相同输入不会重复记入对账历史。已通过的回单不能替换。
- 退出码 0 表示本次操作完成。2 表示参数、权限、状态、数据或读写错误。3 专用于提交或银行核对已完成且存在待复核项目的情况。查询操作本身成功时返回 0。

## 备份与恢复演练

```powershell
& $warden backup "$dir\备份.db" --db "$dir\工资.db"
& $warden restore "$dir\备份.db" --db "$dir\恢复.db"
& $warden payroll --db "$dir\恢复.db" --book 演示 audit --key $auditor
```

恢复时使用新目标。库内保存凭据摘要，个人凭据和已导出的文件需要分别妥善保管。不要把凭据、数据库、真实回单、工资表或导出文件加入版本库。

## 当前边界

- 支持受信任环境下的本地试点。初始目录含全部角色凭据，管理员需分发后分别限制访问。密钥持有者能代表对应角色操作。数据库与导出为明文，直接拿到数据库的人可绕过命令行权限。Windows 上须单独设置目录访问权限。
- 日志校验可以发现部分删改和截断。链头和数据在同一库，无法独立防止整库回滚或同时重写。导出记录表示已授权生成指定摘要的内容。只有事务提交成功才写文件，如发生磁盘故障，还须检查文件是否生成及摘要是否一致。
- 保留标准化的工资输入、行号、算法版本、规则快照及核对结果。回单文件真实性、收款人身份与银行实际到账仍需独立确认。仅处理手动导入的单币种资料，未接银行接口。
