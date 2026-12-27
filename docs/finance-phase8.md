# 第八阶段使用指南 · 账套核算与审计

[架构](Warden-Agent-企业级财务架构与工程化建议.md) · [联合验收](finance-phase8-acceptance.md) · [财务待办](finance-backlog.md)

## 先试一套模拟账

在工程根目录用 PowerShell 运行以下命令。第一条脚本使用临时 SQLite 账套，生成三种测试身份，演练建账、往来、资产、工资、回单、复核、跨月入账、重放和月结。脚本结束后清理这套临时数据。整个过程无需大模型、网络或银行接口。

```powershell
Set-Location -LiteralPath 'D:\warden-agent'
.\.venv\Scripts\python.exe -B scripts\finance_books_demo.py
.\.venv\Scripts\warden.exe finance-books --help
```

输出均为整数分。可核对 `回放一致数` 为 4、`重试新增凭证数` 为 0、`台账核对` 五项差额为零、`三表勾稽` 为真。模拟数据和费率仅供软件测试。

| 输入样例 | 用途 |
| --- | --- |
| [期初](../src/warden_agent/finance/examples/books_opening.json) | 银行存款及实收资本各 20,000 元 |
| [往来](../src/warden_agent/finance/examples/books_trade.json) | 客户、供应商、两张发票、两笔部分核销、一次本地催收记录 |
| [资产](../src/warden_agent/finance/examples/books_asset.json) | 设备卡片、折旧起始月及盘点 |
| [工资](../src/warden_agent/finance/examples/books_salary.json) | 考勤、加班、五险一金、分段税率、分摊及跨月发薪日 |
| [独立模拟回单](../src/warden_agent/finance/examples/books_receipts.csv) | 按工资所属月、工号、流水号和金额核对，CSV 的金额列用元 |
| [规则事件](../src/warden_agent/finance/examples/books_event.json) | 银行比应发到手的金额多 1 分 |

## 使用自己的测试账套

以下命令创建一个独立的练习目录。正式数据须使用各岗位自己的凭据，避免把工资明细、个人凭据和数据库文件放进版本库或共享日志。JSON 使用 UTF-8，拒绝重复键、浮点数和非有限数。月份用 YYYY-MM，日期用 YYYY-MM-DD。

```powershell
$w = '.\.venv\Scripts\warden.exe'
$ex = '.\src\warden_agent\finance\examples'
$folder = Join-Path ([IO.Path]::GetTempPath()) ('warden-training-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $folder | Out-Null
$db = Join-Path $folder 'training.db'
$keys = Join-Path $folder 'keys'
& $w payroll --db $db --book 练习账 init --keys $keys --maker 甲 --reviewer 乙 --auditor 丙
$maker = @('--db', $db, '--book', '练习账', '--key', (Join-Path $keys 'maker.key'))
$reviewer = @('--db', $db, '--book', '练习账', '--key', (Join-Path $keys 'reviewer.key'))
```

### 预览和确认

先用 `preview` 取得凭证草案、规则检查和摘要。读完计划后，分别执行后面的确认命令。确认时会再次核对账套、单据、已发布规则、月结状态和当前版本。建账使用首个报表月之前的平衡凭证，空账套只接受一次。

```powershell
$opening = @('opening', '--config', "$ex\books_opening.json", '--as-of', '2025-12-31')
$plan = & $w finance-books @maker preview @opening | ConvertFrom-Json
$plan.计划
& $w finance-books @maker confirm @opening --digest $plan.摘要

$trade = @('trade', '--config', "$ex\books_trade.json", '--as-of', '2026-09-30')
$plan = & $w finance-books @maker preview @trade | ConvertFrom-Json
$plan.计划.summary
if ($plan.规则结论 -eq 'block') { throw '规则禁止提交' }
if ($plan.规则结论 -eq 'review') {
    $inspection = & $w finance-books @reviewer inspect @trade | ConvertFrom-Json
    $inspection.规则检查
    if ($inspection.摘要 -ne $plan.摘要) { throw '预览已变化' }
    # 练习账演示。正式账套需要独立复核人检查并亲自执行下一行。
    & $w finance-books @reviewer review @trade --digest $inspection.摘要
}
& $w finance-books @maker confirm @trade --digest $plan.摘要

$asset = @('asset', '--config', "$ex\books_asset.json", '--as-of', '2026-10-31')
$plan = & $w finance-books @maker preview @asset | ConvertFrom-Json
$plan.计划.schedule
& $w finance-books @maker confirm @asset --digest $plan.摘要
```

每次读取最新预览。`review` 结论要求独立复核人先用 `inspect` 检查相同文件，确认摘要后执行 `review`，制单人才能 `confirm`。`block` 结论禁止确认。上面演示了往来复核，资产和工资触发同类规则时也要完成复核。

归档成功后再次提交同一确认摘要不会重复入账。`archives` 返回版本目录，`replay --seq 归档序号` 按历史版本重算。`replay` 需要制单或复核身份。确认仅在交易提交时生效，试算、复核和出表会写审计记录。

### 工资与回单

`salary` 确认后产生工资批次。审批、独立银行对账和凭证入账仍使用原有入口。下面用同一练习账提交一份模拟工资。完整可运行示例见[模拟脚本](../scripts/finance_books_demo.py)。

```powershell
$salary = @('salary', '--config', "$ex\books_salary.json", '--as-of', '2026-09-30')
$plan = & $w finance-books @maker preview @salary | ConvertFrom-Json
$plan.计划.totals
$salaryResult = & $w finance-books @maker confirm @salary --digest $plan.摘要 | ConvertFrom-Json
$batch = $salaryResult.批次
& $w payroll --db $db --book 练习账 view --key "$keys\reviewer.key" --batch $batch
& $w payroll --db $db --book 练习账 approve --key "$keys\reviewer.key" --batch $batch
& $w payroll --db $db --book 练习账 reconcile --key "$keys\reviewer.key" --batch $batch --receipts "$ex\books_receipts.csv"
& $w ledger @maker post-payroll --batch $batch --date 2026-10-08
```

- `scheduled`、`paid` 以百分之一天计，`hours` 以百分之一小时计。基薪、时薪、奖金、津贴等以分计。多档加班按工时加权，折算时薪先舍入到分，再按标准工资算法重算。
- `contributions` 中每个数组依次为个人、单位费率，使用万分比。`tax_brackets` 为累计边际档位。发薪年度累计收入、累计扣除、已缴税额和本期额外扣除由输入提供。已扣税超出试算应扣时留待人工核验。调整发薪日或工资参数后需重新审批。
- `allocations` 分摊成本，`payouts` 可按账户别名分配净薪，比例合计 10000。银行核验目前要求同月同一工号一笔独立回单。分账清单供人工复核，多笔实付仍会被标记。
- 工资所属月与发薪月可不同。计划按所属月末或更早的同月发薪日计提工资和单位缴费，按计划发薪日记银行支出。两张凭证在回单通过后同一事务入账。所属月仍需等两张凭证完成才能月结。直接导入旧版工资 CSV 的日期约束保持同月。
- 申报底表按输入费率和累计数计算，必须由财务人员复核。程序不向外付款、不提交税务申报、不联网更新地区政策。

### 总账、台账和三张报表

```powershell
& $w finance-books @maker ledger --start 2026-09 --end 2026-10
& $w finance-books @maker statements --start 2026-09 --end 2026-10
& $w finance-books @maker archives
```

- 总账按借正贷负列示，按自然月闭区间查询。`--config` 可选传入 `{"chart":{"银行存款":"资产","实收资本":"权益"}}` 一类完整科目表，省略时使用账内科目。指定后拒绝表外科目和类别冲突。支持资产、负债、权益、成本、收入、费用。期初来自起始月前的已入账凭证。跨年查询保留历史损益。
- 往来与资产传入本账套截至业务日的完整清单，保留历史原单并追加新记录。后续只写未入账的凭证。已归档发票、核销分配、催收记录、卡片和盘点记录均禁止原地覆盖。往来按服务收入和采购费用全额确认，收付款须全部分配，可跨同一单位多张单据。账龄按到期日计算，催收仅登记本地记录。
- 资产按银行即时收付计价，`start` 指定折旧起始月。按到期月末累计差额法分摊直线折旧。`events` 支持 `inventory` 与 `found`、`impair` 与减值额 `amount`、`dispose` 与处置收款 `amount`。减值按剩余期次重算，处置当月停提，盘点缺失标记待复核。
- 表间勾稽覆盖明细、借贷、损益、现金及权益变动。未结转成本单列在资产侧。默认资金科目为银行存款，往来与工资按经营、资产按投资归类。可传 `{"cash_accounts":["银行存款"],"classifications":{"2026-09/记001":"筹资"}}` 指定手工或 ERP 凭证分类。支持经营、投资和筹资。内部互转不计外部收付。未分类和无法拆分的混合凭证均列入待复核。
- `台账核对` 比较应收账款、应付账款、固定资产、累计折旧和固定资产减值准备。按已有业务清单推算到报表月末，漏提折旧或额外手工记账导致差额时，三表不能显示全部通过。客户名称、资产卡片等明细限制单和复核岗位。没有录入的业务无法从账内自动推断。

### 规则

```powershell
$rules = Join-Path $folder 'rules.json'
& $w finance-books rules-example | Set-Content -Encoding UTF8 -LiteralPath $rules
& $w finance-books rules-test --config $rules --event "$ex\books_event.json" --as-of 2026-10-08
& $w finance-books @reviewer publish --config $rules --as-of 2026-09-30
```

发布对后续操作有效。完整版本列表按生效日追加，既有内容不能改写。规则只允许整数常量或另一数值字段的六种比较。优先级大者优先，同级冲突拒绝，未命中默认放行。生效版本缺失或适用规则缺字段会报错。`rules-test --expected 旧结果.json` 可重放用户留存的评估，归档业务和回单按账内原版本验证。

| 事件 | 核验字段 | 集成范围 |
| --- | --- | --- |
| `trade` | `overdue_days`、`amount_fen` | 未结往来按截止日检查 |
| `payment`、`asset` | `amount_fen` | 本次往来收付款和新增资产凭证的借方总额 |
| `salary_plan` | `amount_fen`、`gross_fen` | 可自定义实发、应发门槛 |
| `salary` | `paid_fen`、`expected_fen` | 计划工资的真实回单输入与试算实发逐人比较 |
| `claim`、`inventory`、`budget` | `invoice_count`、`quantity`、`spent_fen` 和 `budget_fen` | 本地事件评估，待接完整业务台账 |

### 运行范围

SQLite 仅操作独立账库。禁止直接修改主备节点镜像。PostgreSQL 使用 `--schema` 替换 `--db`，连接配置取自 `WARDEN_FINANCE_PG_DSN`。升级旧模式前先备份，再由部署人员执行 `warden finance-pg --schema 模式名 prepare`。原工资审批、对账及过账可走已有 PostgreSQL 服务，见[第七阶段指南](finance-phase7.md)。新增核算命令尚未全部开放到双机接口。

原始业务清单按确认版本保存在账库中，工资输入保存在工资批次内。摘要和审计链用于识别单项篡改，不能防止有整库写权限的人重写整条链或回退整库。账库、导出、凭据和打印输出须按敏感信息管理。
