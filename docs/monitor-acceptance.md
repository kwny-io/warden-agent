# Warden 第四阶段联合验收

**本地模拟场景通过。** 本轮按[企业级财务架构第四阶段](Warden-Agent-企业级财务架构与工程化建议.md)分工，在[第三阶段账套与双人月结](ledger-acceptance.md)的基础上新增 ERP 文件导入、持续审计、本地机器学习与预测分析。操作步骤和六个月样例见[使用指南](monitor-workflow.md)。

## 三个窗口与主会话的验收

| 分工 | 可检查的交付 | 主会话复跑 |
| --- | --- | ---: |
| 01 财务数据与规则引擎 | [ERP 解析和映射](../src/warden_agent/finance/erp.py)，逐行校验、原始文件摘要、单账套单月、借贷平衡、保留前导零 | [64 项通过](../tests/test_finance_erp.py) |
| 02 核算与预测 | [历史费用筛查与滚动预测](../src/warden_agent/finance/insights.py)，复用[本地孤立森林](../src/warden_agent/finance/anomaly.py)，逐月回测和压力情景 | [12 项通过](../tests/test_finance_insights.py) |
| 03 权限与审计 | [风险快照和人工反馈](../src/warden_agent/finance/risk_store.py)，账套和月份隔离、反馈留痕、重扫与证据变更处理 | [7 项通过，另含 6 个子测试](../tests/test_finance_risk_store.py) |
| 主会话 | [命令行](../src/warden_agent/finance/journal_cli.py)、[入账事务](../src/warden_agent/finance/journal_service.py)、[角色及日志](../src/warden_agent/finance/journal_controls.py)、[持续审计和预测服务](../src/warden_agent/finance/monitor.py)、[离线看板](../src/warden_agent/finance/cash_dashboard.py) | [17 项集成测试通过](../tests/test_finance_monitor.py) |

**第四阶段共 100 项通过**，已计入财务、命令行、架构与备份相关回归的 **420 项通过、1 项跳过、0 项失败**。子测试不重复计数。唯一跳过的是 [PostgreSQL 备份端到端测试](../tests/test_backup_retention.py#L159)，本机缺少 `pg_dump` 和 `pg_restore`。SQLite 同机复制恢复后可读取原复核结论及依据。未运行仓库全部测试。

Ruff 静态检查通过，29 个文件格式检查通过。mypy 严格检查 39 个文件通过。财务目录 Bandit 未报告中高等级问题。`git diff --check` 通过。

## 命令行实测结果

在新的临时目录中使用实际 `warden.exe`，以制单、复核、审计三份模拟凭据执行操作。2026 年 4 月至 9 月每月 6 张凭证、12 条分录，合计 36 张凭证、72 条分录。4 月至 8 月均无待复核项。9 月自动筛查命中 3 项，手工重扫未产生重复发现。用模拟说明将其中一项标为正常业务后，剩余 2 项待复核。

| 验证对象 | 触发原因 | 验收结果 |
| --- | --- | --- |
| 9 月 5 日两张各 780.00 元的办公费凭证 | 日期和整张分录组合完全相同 | `DUPLICATE_VOUCHER` 为记002、记003 各生成一项，能查到对方凭证号 |
| 9 月 13 日一张 8,000.00 元办公费凭证 | 20 个历史样本在 610.00 至 914.00 元，超过历史区间一个跨度 | `OUTSIDE_RANGE` 命中。模型得分 0.61266，低于 0.65 阈值 |
| 9 月租赁费 | 历史样本只有 5 个 | 明示跳过模型，仍执行重复检查 |
| 单独构造 15 笔 1.00 元和 1 笔 100.00 元历史费用 | 当月 99.99 元仍在历史范围内 | 本地孤立森林独立命中，分数 0.86453。集成测试验证发现项落库，同月 1.00 元未命中 |

以上是模拟规则和模型路径验证。样本没有真实业务标签，无法据此估计实际误报率、漏报率或违规概率。

## 预测交叉验算

假设 2026 年 9 月末银行存款余额为 8,000.00 元。基准情景使用近三月按 1、2、3 加权的流量。压力情景对各月基准流入下调 10%、流出上调 10%。单位为人民币元。

| 预测月 | 基准流入 | 基准流出 | 基准期末 | 压力流入 | 压力流出 | 压力期末 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 2026-10 | 36,966.67 | 35,666.67 | 9,300.00 | 33,270.00 | 39,233.34 | 2,036.66 |
| 2026-11 | 37,116.67 | 35,766.67 | 10,650.00 | 33,405.00 | 39,343.34 | −3,901.68 |
| 2026-12 | 37,130.56 | 35,772.23 | 12,008.33 | 33,417.50 | 39,349.45 | −9,833.63 |

主会话另用标准库直接读取六份 CSV 中编码 001 的行，以 Decimal 独立验算。两种情景的六个期末余额逐分一致。按当时可用月份逐月回测，7 至 9 月净流量绝对误差为 633.34、533.33、516.67 元，平均 561.11 元。只有三次回测，尚不足以判断真实预测精度。

重新执行[指南内脚本](monitor-workflow.md)生成的 HTML 和浏览器核验版本逐字节一致。离线 Chromium 在 1280 和 390 像素宽度下均显示两条情景曲线、六行预测数据和正确的审计统计，11 月首次缺口提示可见。方法与摘要可展开，页面和表格没有横向溢出，未观察到外部请求或控制台错误。初版测试误将 `http-equiv` 安全策略标签判为外链，已更正断言并复测。

## 关键失败路径

- 没有预览记录、预览后修改 CSV 或 JSON、改用其他账套、已结期间补录均被拒绝。预览结束后凭证表仍为空，操作留痕。
- 两个独立连接并发确认同一文件，新增数分别为 6 和 0。另一组试验中末张凭证发生来源冲突，前五张一起回滚。
- 先入 9 月再补早期月份会刷新 9 月。相同证据的人工结论保留，旧扫描摘要失效。追加第三张相同凭证后，重复组证据变化，原结论仍可追溯，新线索需要重新复核。
- 删除预览证据后不能导入。故意改写 9 月风险记录后，再补录 8 月时触发校验，8 月凭证和本次入账事件一起回滚。
- 复核人无法代替审计员反馈，制单人无法查阅风险详情或预测。旧库可显式筛查。未有匹配扫描时，预测报告不把审计统计当成零。
- 新增未来月份不改变此前截止月的预测。历史缺月、缺科目时暂停。非资产科目拒绝处理。HTML 避免写入反馈原文，拒绝覆盖旧文件。封锁网络连接和域名解析后完成命令行联测。

## 复跑方式

在仓库根目录运行，下列命令依次执行第四阶段专项和相关回归。二者测试范围有重叠。

```powershell
$env:PYTHONUTF8="1"
.\.venv\Scripts\python.exe -u -B -m pytest -p no:cacheprovider --tb=short -rs tests/test_finance_erp.py tests/test_finance_insights.py tests/test_finance_risk_store.py tests/test_finance_monitor.py
$tests = @(Get-ChildItem -Path tests/test_finance*.py | ForEach-Object { "tests/$($_.Name)" })
.\.venv\Scripts\python.exe -u -X faulthandler -B -m pytest -v -p no:cacheprovider --tb=short -rs @tests tests/test_cli.py tests/test_cli_commands.py tests/test_cli_stuck_notify.py tests/test_architecture.py tests/test_backup_restore.py tests/test_backup_retention.py
```

## 尚未覆盖

- ERP 仅验证本地 UTF-8 CSV 和 JSON 映射，未连接厂商生产接口、执行写回或接入银行。余额由调用者提供。
- 审计在新增凭证时触发，风险提示交由人工判断。反馈用于留痕和统计，尚未用于自动训练、阈值调整或强制拦截结账。
- 当前使用本地 SQLite，账库和导出文件为明文。链头和记录在同一个库内，不能独立抵御整库回滚或全部重写。大账套历史重算耗时、生产并发、断电恢复、跨机恢复及连续真实业务周期仍待验证。
