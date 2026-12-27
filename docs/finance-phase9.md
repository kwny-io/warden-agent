# 第九阶段使用指南 · 成本、预算与智能审计

[架构](Warden-Agent-企业级财务架构与工程化建议.md) · [账套与总账](finance-phase8.md) · [联合验收](finance-phase9-acceptance.md) · [待办](finance-backlog.md)

## 用模拟工厂走一遍

在带有项目虚拟环境的工程根目录执行。演练会创建临时 SQLite 库和三份练习凭据，退出后清理。输入是合成数据，核算、审计和预测都在本机运行，无须配置模型 API。

```powershell
.\.venv\Scripts\python.exe -B scripts\finance_management_demo.py
.\.venv\Scripts\warden.exe finance-books --help
```

输出金额为整数分。先看 `cost.difference`、`三表勾稽` 和 `台账核对`，再看 `budget` 的可用金额、审计线索、工单状态和预测。这个例子将跨月生产、销售与部门预算放在同一账套中，故意安排一次超支占用和一组可疑的补充资料。

## 在新练习账中逐步操作

先执行[第八阶段建账段落](finance-phase8.md#使用自己的测试账套)中的首个 PowerShell 代码块，取得 `$w`、`$ex`、`$keys`、`$maker`、`$reviewer`。用空练习账开始，不执行该页后面的业务。三种身份在本段中仅用于演示。实际使用时由不同人员分别保管和使用自己的凭据。连接已有 PostgreSQL 测试账套时，以 `--schema` 替换 `--db`，连接串通过 `WARDEN_FINANCE_PG_DSN` 提供。

```powershell
$auditor = @('--db', $db, '--book', '练习账', '--key', (Join-Path $keys 'auditor.key'))
$cost = @('cost', '--config', "$ex\management_cost.json", '--as-of', '2026-09-30')
$c = & $w finance-books @maker preview @cost | ConvertFrom-Json
$c.计划.summary
$c.规则结论
```

查看采购、领料、制造费用和完工销售明细后，再按预览摘要确认。`block` 必须先修正原因。若返回 `review`，需复核人先执行 `inspect` 和 `review`，下方预算演示了这两个动作。空练习账的这份成本样例可直接确认。

```powershell
& $w finance-books @maker confirm @cost --digest $c.摘要
$budget = @('budget', '--config', "$ex\management_budget.json", '--as-of', '2026-09-30')
$b = & $w finance-books @maker preview @budget | ConvertFrom-Json
$b.计划.summary
$b.计划.approvals
& $w finance-books @reviewer inspect @budget
```

独立核对占用、执行依据及释放金额。确认同意后才执行下面的复核和归档。

```powershell
& $w finance-books @reviewer review @budget --digest $b.摘要
& $w finance-books @maker confirm @budget --digest $b.摘要
$period = @('--start', '2026-08', '--end', '2026-09')
& $w finance-books @maker statements @period
& $w finance-books @maker outlook @period --config "$ex\management_forecast.json"
$scan = & $w finance-books @auditor smart-audit @period --config "$ex\management_audit.json" | ConvertFrom-Json
$scan.结果.findings
& $w finance-books @auditor audit-show --seq $scan.档案序号
```

配置文件使用 UTF-8 JSON。数量采用最小计量单位，金额一律传整数分。更改已预览的业务数据后重新预览和复核。成本和预算清单在原有 `events` 尾部追加，保留历史原单及顺序。已锁定期间禁止补写。重复确认同一有效摘要不会重复制证。

## 输入与核对口径

| 示例 | 核对重点 |
| --- | --- |
| [成本事件](../src/warden_agent/finance/examples/management_cost.json) | `purchase`、`issue`、`pool`、`allocate`、`finish`、`sale` 按日期和当天输入顺序处理。领用按库存移动平均成本，分摊用整数权重。生产订单可以保留在产品，完工品可以再次领用。样例购销即收付，成本池归集已支付金额，不拆税、不另生成工资。 |
| [部门预算](../src/warden_agent/finance/examples/management_budget.json) | 按 `department`、`account`、`period` 管理。`set`、`adjust` 和超额事件须复核。`reserve` 占用，`execute` 引用同期间有效凭证及占用编号，`release` 释放剩余金额。执行核对科目借方净额，禁止重复执行或直接冲销已绑定的原单。 |
| [补充资料](../src/warden_agent/finance/examples/management_audit.json) | 提供脱敏主体、发票和转账。检查重复票号、近似名称、共同所有人、关联转账和资金环路。补充数据的真实性由提供方核实，查看快照时可比对原凭证是否变化。 |
| [预测假设](../src/warden_agent/finance/examples/management_forecast.json) | `window` 是历史窗口，`season` 是季节周期，`horizon` 是预测期数。合同的收入、成本、回款分别作为情景输入。历史回测和带假设的未来预测分开查看，避免把未来合同当作历史实绩。 |

## 审计跟进与模型

`smart-audit` 由复核人或审计员运行。按借方科目比较局部离群因子（LOF）和统计过程控制（SPC），样本不足时跳过对应判断。对固定定价等非自然分布的金额，将 `benford_natural` 设为 `false`。单次最多十万张凭证、五十万条分录，每类补充资料最多一万条。线索需要人工核实，不能单独据此定性或处置人员。

工单采用 `case --as-of 日期 --config 动作.json`。每次提供唯一 `request_id` 和说明 `note`。同一请求重试应保留原始内容。用 `cases --as-of 日期` 查询状态、历史和逾期。

1. 审计员发起 `open`，传快照序号 `scan`、线索编号 `finding` 和期限 `due`。责任人为账套制单人。
2. 责任人用 `submit` 和 `--evidence 本地文件` 提交。除发起外，各动作须传工单号 `case` 和当前序号 `expected_seq`。系统从文件计算摘要，原件另行保管。
3. 复核人可 `return` 退回补证或 `verify` 确认。审计员用 `close` 关闭已复查的工单。过期序号和越权动作会被拒绝。

本地孤立森林由复核人运行 `model-train`。配置含递增 `version`、特征名 `features`、独立的训练、校准和验证集，可传 `feedback` 反馈。用 `model-activate` 提交版本与摘要，重训核验后启用。回退时指定历史版本及其摘要。复核人或审计员通过 `model-score` 对同一特征顺序的样本评分。训练配置及模型会入库，使用脱敏输入。参见[完整生命周期测试](../tests/test_finance_management.py)和[反馈、阈值测试](../tests/test_finance_audit_models.py)。

## 第八阶段延续

- `organization` 管理组织和岗位版本。`consolidate` 要求复核权限和每个成员账套的独立凭据，按期间汇率换算和指定往来抵消。`template-check` 用映射和实际文件做预检，成功时保留版本及摘要。详见[命令行样例](../tests/test_finance_management_cli.py)。
- `dimensions` 查看分级科目、部门和项目。`layout` 汇总三表、现金收付及比较期，遇到无法唯一拆分的收付须先复核。`adjust` 的 `reverse`、`period_close`、`year_close` 经过预览、复核、确认。损益结转和月结锁定是两个步骤。[结转和冲销示例](../tests/test_finance_phase9_pg.py)。
- 往来支持预收预付、核销、税额、退货退款及坏账。资产支持赊购、估计变更和盘盈盘亏。月结核查漏提折旧。[往来及资产样例](../tests/test_finance_phase9_assets_trade.py)。工资按[多账户回单样例](../tests/test_finance_payroll_split.py)逐笔核对。
- `bank-register` 由制单人核对银行流水与凭证分录，复核人用 `bank-save --digest 摘要` 和同一期间、原文件归档。`balanced` 表示余额调节相符，`cleared` 还要求没有未达项。下一期承接前期 `carry` 和银行余额。归档后该科目截至期末不能补记。`attachments` 将每个 `--file` 的名称、字节数和摘要关联到凭证，原件须自行妥善保存。[跨期测试](../tests/test_finance_management.py)。
- 双机客户通过 `finance-ha run --operation books --config 请求.json` 及既有节点、账套和鉴权参数提交。配置最多 8 MiB，业务内容内联，重试须保留请求号和原始字节。支持七类核算、总账、辅助账、三表、预测、发布和回放。参见[接管重试样例](../tests/test_finance_books_ha.py)。专项审计工单与模型使用直连测试账套，不直接修改主备镜像。

演练未连接银行、税务、外部 ERP 或模型服务。生产试点前请复核[待办](finance-backlog.md)中的专业签收、安全、现场恢复与真实数据验证条件。
