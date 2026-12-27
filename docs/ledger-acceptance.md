# Warden 第三阶段首轮联合验收

本轮完成[企业架构建议](Warden-Agent-企业级财务架构与工程化建议.md)中的多账套凭证、月结控制、报表与离线经营看板，并补齐[上一轮](payroll-acceptance.md)的历史工资重算。操作入口见[账套使用指南](ledger-workflow.md)。

**验收结论为本地模拟场景通过。** 三个子会话提供模块与专项测试，主会话统一合入项目，在磁盘 SQLite 库和实际 Windows 命令行重新验收。没有使用真实账套或发起支付。

## 按交付范围复核

| 负责窗口 | 交付物 | 主会话复跑结果 |
| --- | --- | --- |
| 01 财务数据与规则引擎 | [凭证存储与期间锁定](../src/warden_agent/finance/journal_store.py)，账套隔离、借贷校验、来源去重、整月完整性和跨年锁定 | [31 项通过](../tests/test_finance_journal_store.py) |
| 02 工资核算与银行对账 | [工资历史重算和凭证](../src/warden_agent/finance/payroll_posting.py)，按当时上限重算，分开生成计提与发放凭证 | [32 项通过](../tests/test_finance_payroll_posting.py) |
| 03 权限审批与审计追踪 | [月结双人复核和审计链](../src/warden_agent/finance/journal_controls.py)，自批拦截、变更后重新申请、摘要和链头校验 | [7 项通过，含 38 个子测试](../tests/test_finance_journal_controls.py) |
| 主会话 | [统一事务与月结](../src/warden_agent/finance/journal_service.py)、[本地命令行](../src/warden_agent/finance/journal_cli.py)、[报表和经营看板](../src/warden_agent/finance/journal_report.py) | [15 项集成测试通过](../tests/test_finance_journal_service.py) |

本轮新增的 85 项包含在 320 项通过的相关回归中。38 个子测试没有重复计入。另有 [1 项 PostgreSQL 备份端到端测试](../tests/test_backup_retention.py#L159)因缺少 pg_dump 和 pg_restore 跳过。本轮 SQLite 备份恢复通过。未运行仓库全部测试。

Ruff 静态检查通过，指定的 19 个文件格式检查通过，mypy 严格检查 30 个文件通过。财务目录的 Bandit 检查未报告中高等级问题，git diff --check 通过。

## 真实命令、模拟业务

在两个独立临时目录中各创建一个模拟账套。通过 `warden.exe` 逐月导入、制单人申请、复核人查看逐张明细并按所见摘要确认，随后从审计员身份生成月报。两次输出的 HTML 文件逐字节一致。

| 月份 | 收入（元） | 费用（元） | 收支差额（元） | 凭证数 | 最终状态 |
| --- | ---: | ---: | ---: | ---: | --- |
| 2026-07 | 32,000.00 | 19,800.00 | 12,200.00 | 2 | 已结账 |
| 2026-08 | 38,000.00 | 24,500.00 | 13,500.00 | 2 | 已结账 |
| 2026-09 | 42,680.50 | 22,580.50 | 20,100.00 | 4 | 已结账 |

7 月和 8 月只用模拟服务收入和办公费练习跨期。9 月加入 3 人模拟工资，按原始快照重算得到应发 20,900.00 元、个人扣款 2,540.00 元、试算实发 18,360.00 元。独立回单通过后计提和发放各一张凭证。9 月借方和贷方发生额分别为 86,161.00 元。月结后查询到入账、申请、复核、结账、出表和审计日志。

离线 Chromium 在 1280 和 390 像素宽度下都显示 9 行科目、6 条收入费用对比条和正确合计。凭证集摘要可展开，没有网络请求、页面级横向溢出或浏览器控制台错误。窄屏表格在自身区域横向滚动。

## 关键失败路径

- 模拟删除较早未结月份的整月凭证时，初版允许提交后续月结。已复现并修复。现在将凭证月份清单与已校验的入账和月结事件交叉核对，发现缺月会阻止出表、申请或结账。
- 旧工资批次按历史规则重算成功。现行规则变更不会恢复旧版本的入账权限。未对账、仍有差异、缺失回单索引、跨月日期均被拦截。
- 两个连接同时提交工资，新增数分别为 2 和 0。人为制造第二张凭证的科目类别冲突时，两张凭证都未入库。
- 申请后新增凭证会撤销原申请，原样重复导入不撤销申请。过期摘要、自批、跨角色查阅、锁定期间补录或变更工资规则均被拒绝。
- 封锁网络连接和域名解析后跑通 CLI 集成测试。单月 XLSX 导入后结账，备份恢复到同机新库，摘要、金额和锁定状态保持一致。

## 可复现的回归命令

```powershell
$tests = @(Get-ChildItem -Path tests/test_finance*.py | ForEach-Object { $_.FullName })
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider --tb=short -rs @tests tests/test_cli.py tests/test_cli_commands.py tests/test_cli_stuck_notify.py tests/test_architecture.py tests/test_backup_restore.py tests/test_backup_retention.py
```

## 尚未验收

真实企业连续三个工资周期、跨机恢复、物理断电、生产并发与数据安全仍待验证。当前凭证范围为本地账库，工资使用同月汇总模板，锁账不包含损益结转或反结账。看板只展示本库发生额与累计，不包含外部期初和法定财务报表。
