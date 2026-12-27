# Warden 第四阶段使用指南

在 [本地账套](ledger-workflow.md) 上用 `warden ledger` 接收 ERP 导出文件、追踪审计线索和预测资金余额。所有运算都在本机完成。初次使用请先阅读[模拟验收记录](monitor-acceptance.md)。本轮没有引入大模型 API、常驻定时任务或 ERP 服务账号。

## 权限和操作顺序

| 入口 | 可用角色 | 结果 |
| --- | --- | --- |
| `erp-preview` | 制单人、复核人 | 试写后回滚，列出凭证、来源单号、分录和预计新增数，留下预览事件和文件摘要 |
| `erp-import` | 制单人 | 按已预览的文件摘要确认导入。新凭证触发筛查，已结期间拒绝写入 |
| `scan` | 复核人、审计员 | 重算指定月份，查看训练样本量、算法、阈值、发现项和当前状态 |
| `risks` | 复核人、审计员 | 读取匹配当前凭证和算法版本的发现项。老账套无记录时先运行 `scan` |
| `feedback` | 审计员 | 按扫描摘要和发现项编号登记一次带依据的结论 |
| `risk-history` | 复核人、审计员 | 查看历史扫描快照与反馈。查询行为另记入 `audit` 操作日志 |
| `forecast` | 复核人、审计员 | 返回两种情景、回测、缺口提示及匹配的审计统计，可选独立 HTML |

## 用六个月的模拟账套复现

在仓库根目录打开 PowerShell。以下脚本会新建临时目录、模拟凭据、SQLite 文件和静态看板，重复执行使用不同目录。脚本中的数量和金额断言只适用于随附样例。实际账套应由不同人员保管凭据，在确认预览明细和原始单据后再分别执行导入与反馈。

```powershell
$ErrorActionPreference = "Stop"
$env:PYTHONUTF8="1"
$env:PYTHONDONTWRITEBYTECODE="1"
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)
$warden = ".\.venv\Scripts\warden.exe"
$ex = ".\src\warden_agent\finance\examples"
$dir = Join-Path ([IO.Path]::GetTempPath()) ("warden-monitor-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $dir | Out-Null
$base = @("--db", "$dir\演示.db", "--book", "审计演示")
$ma = @("ledger") + $base + @("--key", "$dir\keys\maker.key")
$rv = @("ledger") + $base + @("--key", "$dir\keys\reviewer.key")
$au = @("ledger") + $base + @("--key", "$dir\keys\auditor.key")
$month = "2026-09"
$map = "$ex\erp_mapping.json"
& $warden payroll @base init --keys "$dir\keys" --maker 制单甲 --reviewer 复核乙 --auditor 审计丙
if ($LASTEXITCODE) { throw "初始化失败" }
foreach ($file in (Get-ChildItem -Path "$ex\erp_2026_*.csv" | Sort-Object Name)) {
    $preview = & $warden @ma erp-preview --csv $file.FullName --mapping $map | ConvertFrom-Json
    if ($LASTEXITCODE -or $preview.预计新增 -ne 6) { throw "预览不符" }
    $posted = & $warden @ma erp-import --csv $file.FullName --mapping $map --digest $preview.文件摘要 | ConvertFrom-Json
    if ($LASTEXITCODE -or $posted.新增凭证数 -ne 6) { throw "导入不符" }
    $posted.持续审计 | ConvertTo-Json -Compress
}
$scan = & $warden @rv scan --month $month | ConvertFrom-Json
if ($LASTEXITCODE -or $scan.统计.待复核 -ne 3) { throw "审计结果不符" }
$scan.发现项 | ConvertTo-Json -Depth 6
# 只在本例中模拟一次人工核实。真实账套应按原始单据逐项确认。
$case = $scan.发现项[0]
if ($case.finding.code -ne "DUPLICATE_VOUCHER") { throw "首项非重复凭证" }
$result = & $warden @au feedback --month $month --digest $scan.扫描摘要 --item $case.id --decision normal --note "仅作演练，假设已核对两笔不同订单" | ConvertFrom-Json
if ($LASTEXITCODE -or $result.复核结果.status -ne "normal") { throw "反馈未保存" }
$risks = & $warden @rv risks --month $month | ConvertFrom-Json
if ($LASTEXITCODE -or $risks.统计.待复核 -ne 2) { throw "剩余待复核数量不符" }
$log = & $warden @au risk-history --month $month | ConvertFrom-Json
if ($LASTEXITCODE -or $log.审计历史.Count -ne 2) { throw "审计历史不符" }
$html = "$dir\现金流预测.html"
$forecast = & $warden @rv forecast --month $month --account 银行存款 --closing 8000.00 --html $html | ConvertFrom-Json
if ($LASTEXITCODE -or $forecast.基准[2].期末 -ne "12008.33" -or $forecast.压力[1].期末 -ne "-3901.68") { throw "预测验算不符" }
$forecast | ConvertTo-Json -Depth 5
$audit = & $warden @au audit --month $month | ConvertFrom-Json
if ($LASTEXITCODE -or ($audit.月结审计.action -notcontains "feedback")) { throw "操作链不符" }
$audit.月结审计.action
```

输出路径保存在 `$html`。看板可离线打开，只含汇总和追溯摘要。它不会随新凭证自动刷新。重新运行时请用新的 `.html` 文件名，已有文件不会被覆盖。省略 `--html` 只返回 JSON。凭证和看板均按明文管理，请限制本地目录的读写权限。

## 换成自己的 ERP 导出格式

1. 在副本上调整[映射配置](../src/warden_agent/finance/examples/erp_mapping.json)。`system` 是稳定的来源系统标识，`columns` 将七个字段对应到 CSV 列名，`accounts` 将科目编码对应到账套中的科目名和类别。同一科目类别须一致。
2. 参照[单月样例](../src/warden_agent/finance/examples/erp_2026_09.csv)导出 UTF-8 CSV。表头顺序可变，列名须与映射完全一致。账套名必须匹配，来源单号按文本保留前导零，业务日期用 YYYY-MM-DD，金额按人民币元填写，至多两位小数。每行借贷一方为正，另一方为空或零。每张凭证至少涉及两个不同科目且借贷平衡。
3. 在未锁定月份先运行 `erp-preview`。核查来源系统、月份、预计新增及逐张分录后，把返回的 `文件摘要` 传给 `erp-import --digest`。摘要覆盖 CSV 和 JSON 的原始字节，任一文件改动都要重新预览。预览不替代审批，现有审批要求见[月结规则](ledger-workflow.md)。
4. 同一账套、来源系统、来源单号应唯一标识一张凭证。若 ERP 单号每年重置，导出时应带上年度，使标识稳定且唯一。原样重试新增数为零，内容冲突或同月凭证号碰撞会回滚整批。改来源系统和单号会改变去重身份。工资专用科目和 `PAY-` 编号仍走[工资对账及入账流程](payroll-workflow.md)。

这是本地单向文件导入。没有自动拉取、实时同步、写回 ERP 或发起付款。保留原始 CSV、映射文件和凭据，升级前先备份原账库。

## 如何解释审计线索

- 新增手工、工资或 ERP 凭证时，在同一事务内筛查本月。补录早期月份还会按时间顺序重算后续有凭证的月份。失败时本次入账与筛查一起回滚。
- 规则检查同一凭证内重复分录，以及同日所有分录组合完全一致的凭证。后一种按凭证各产生一条线索。两条线索有可能来自同一组业务。
- 每个费用科目按单张凭证汇总借方金额。仅用此前月份的样本训练本地孤立森林。少于 16 个样本会明确跳过模型，全部金额相同时改用定额偏离规则。模型分数达到 0.65 标记 `ISOLATION_FOREST`，低于阈值但向区间外偏离超过一个历史跨度时由 `OUTSIDE_RANGE` 提醒。分数不代表违规概率。
- `confirmed` 表示确认异常，`normal` 表示正常业务，`false_positive` 表示误报。反馈必须写明依据，避免在备注中输入敏感个人信息。已复核项禁止重复确认。凭证或参考样本变化时须重新取得扫描摘要。相邻扫描中证据完全相同的项目沿用反馈，证据变化或消失后再出现的项目需要重新复核。
- `命中项数` 含已反馈项目，`统计.待复核` 仅统计尚未判断的项目。`已复核中误报占比` 只计算本月当前已反馈项。分母为零时显示“暂无反馈”。该比例无法衡量漏报，也不能代表模型准确率。反馈不会直接训练模型、改写凭证或自动阻止结账。

## 如何解释预测

`--account` 指定一个有实际资金含义的资产科目，`--closing` 填写该科目截止月的已核实期末余额，单位为元。演练中的 8,000 元为假设值。系统按所选科目的借方、贷方发生额分别估算流入、流出。预测只读取截止月及以前的凭证，不做跨账户合并抵销。

至少需要连续三个月。所读历史中出现断月或选定科目缺失时，程序返回暂停原因和空预测序列。自动化调用还应检查 `汇总.状态` 是否为“已预测”，退出码 0 仅表示成功生成结果。非法参数、非资产科目、凭据或账套校验失败时返回 2。

基准情景将最近三个月从旧到新按 1、2、3 加权，流入和流出分别四舍五入到分，滚动预测三个月。压力情景将各月基准流入下调 10%、流出上调 10%，按压力情景独立累加余额。每个月末负余额单独列出缺口。逐月回测只用当时可见的前三个月预测下一月，报告净流量平均绝对误差。只有三个月数据时没有可回测月份。

看板分开展示本月凭证集摘要和截至该月的历史凭证摘要。使用相同截止月、历史凭证、余额和科目可复核情景结果。没有匹配的审计快照时，审计统计留空并提示先执行 `scan`。
