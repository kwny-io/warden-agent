# 第九阶段联合验收 · 离线管理会计与智能审计

[操作指南](finance-phase9.md) · [待办](finance-backlog.md) · [上期验收](finance-phase8-acceptance.md)

## 结论

本地合成数据通过成本、部门预算、智能审计、整改、预测和模型版本联测。三个窗口分别负责成本与对账、预算与组织、审计与报表模板。并行任务覆盖跨期账务和预测、往来资产及主备、模板工资及模型。主会话把结果接入鉴权、审核、入账和档案服务，并独立运行组合场景。

本轮财务和相关回归在 Windows 上使用 SQLite 和独立临时 PostgreSQL 17.12。**1,460 项通过、1 项跳过、44 个子测试通过、0 项失败**，耗时 148.58 秒。跳过的是 [导出目标的符号链接保护](../tests/test_finance_delivery.py)，当前 Windows 账户无权创建符号链接。财务包 76 个文件的行与分支综合覆盖率为 **92.70%**。统计范围仅为下列测试和财务包。仓库全量 CI 应按对应提交的远端运行另行核查。

## 金额与交叉核对

以下是[独立演练](../scripts/finance_management_demo.py)实测，均为整数分。另用操作指南的 PowerShell 命令在新练习账跑通预览、复核、确认、报表、预测和审计快照。

| 验收项 | 实测结果 |
| --- | --- |
| 八月采购、领料和生产 | 采购 1,001，共同费用 101，分摊给车间 67、订单 B 34。车间再分给订单 A。 |
| 九月完工销售 | 销售收入 900，成本 334，净利润 566。原材料 400、库存商品 334、在产品 34、已售成本 334 合计 1,102，与投入一致。 |
| 总账和报表 | 7 张凭证，5 个成本相关科目差额全部为零，三表勾稽通过，账库完整性通过。 |
| 预算 | 预算 500，占用 600，执行 334，释放 266，期末可用 166。两次超额事件保留复核要求。执行绑定销售凭证的成本分录，未增加凭证。成本与预算重试各新增 0 张。 |
| 审计和整改 | 模拟补充资料产生重复发票、资金环路、两条关联转账、共同控制人共 5 条线索。首条完成提交、复查和关闭。另测退回补证、过期序号和越权拒绝。 |
| 样本限制 | 本例只有 7 张凭证，LOF 和 SPC 未给出统计异常。单独用构造的样本测试统计方法及不适用时的跳过逻辑。 |
| 十月预测 | 两个月历史叠加模拟合同，收入 100,450、成本 30,167、现金净流量 59,899。示例只验证计算，不能据此认定预测准确率。 |
| 模型 | 版本 1 训练、启用、评分，收到反馈后训练并启用版本 2，再回到版本 1。错误摘要、版本重复、未授权启用均被拒绝。 |

## 复验入口

| 范围 | 证据与场景 |
| --- | --- |
| F901、F902 | [成本](../tests/test_finance_costing.py)、[预算](../tests/test_finance_budget.py)、[业务联合测试](../tests/test_finance_management.py)覆盖负库存、成本池向自身分摊的拦截、跨月尾差、跨期预算、原凭证金额差异、审批后变化和重复请求。 |
| F903 至 F905 | [异常和关联分析](../tests/test_finance_smart_audit.py)及联合测试覆盖数据适用性、近似匹配、关系图、凭证变化、工单责任人、证据摘要及档案缺失。 |
| F906、F907 | [滚动回测](../tests/test_finance_outlook.py)、[模型版本](../tests/test_finance_audit_models.py)覆盖季节参照、合同假设、样本隔离、标签反馈、校准与验证。 |
| 第八阶段数据与核算 | [组织](../tests/test_finance_organization.py)、[模板](../tests/test_finance_import_templates.py)、[命令行](../tests/test_finance_management_cli.py)、[多维账](../tests/test_finance_ledger_extensions.py)、[三表模板](../tests/test_finance_report_layout.py)、[往来和资产](../tests/test_finance_phase9_assets_trade.py)、[分账工资](../tests/test_finance_payroll_split.py)。 |
| 银行与附件 | [调节表](../tests/test_finance_bank_register.py)及联合测试覆盖制单核对、复核归档、防重复、历史补入拦截、未达项下期清账及附件去重。月结测试另验证漏提折旧时拒绝结账。 |
| 双库与接管 | [SQLite 和 PostgreSQL 配对](../tests/test_finance_phase9_pg.py)覆盖跨年结转、开放期冲销、成本预算和档案回放。[双机服务](../tests/test_finance_books_ha.py)覆盖本机 ASGI、请求上限、异常配置、回执丢失及接管重试。 |

在项目根目录运行下列 PowerShell 命令。先按[统一的测试参数](../tests/test_postgres_integration.py)配置隔离的 PostgreSQL 实例，将 `PGPORT` 设为该实例的端口。不要指向业务库。环境缺失会导致数据库测试跳过。临时目录每次使用新名称。

```powershell
$base = Join-Path ([IO.Path]::GetTempPath()) ('warden-verify-' + [guid]::NewGuid().ToString('N'))
$env:COVERAGE_FILE = $base + '.coverage'
$tests = @(Get-ChildItem tests/test_finance*.py | ForEach-Object { "tests/$($_.Name)" })
$tests += @('tests/test_cli.py','tests/test_cli_commands.py','tests/test_cli_stuck_notify.py','tests/test_architecture.py','tests/test_backup_restore.py','tests/test_backup_retention.py','tests/test_pg_concurrent_init.py')
.\.venv\Scripts\python.exe -B -m pytest -o addopts= -q -p no:cacheprovider --tb=short -rs @tests --basetemp $base --cov=warden_agent.finance --cov-report=term
```

Ruff 对 `src tests scripts` 检查通过。财务包和新脚本、测试的格式检查通过。严格 mypy 覆盖应用源码和新增脚本、测试共 237 个文件。Bandit 中等及以上严重度和置信度检查通过。

从候选提交导出干净源码并离线构建 wheel，确认安装包中有四份管理会计示例。用临时目录中解包的模块和项目虚拟环境的依赖运行第八、九阶段演练，两套模拟账三表核对均通过。另运行交付审计、台账、单次推送、回执和 CI 证据五个测试文件，262 项通过。

## 不能从本轮推断的结果

演练阻断了网络连接和域名解析。没有使用真实员工、客户或生产凭据，没有实际付款、申报、催收或外部发票验真。审计发现须保留人工复核，附件和整改证据只存摘要及相关元数据。双机验证在同一台机器上运行。第七阶段的大规模测试不能推算本轮历史快照、审计或模型的吞吐。跨物理机断电、专业签收、安全复核、长期负载和真实数据试运行继续列入待办。
