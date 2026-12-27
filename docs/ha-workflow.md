# Warden 第六阶段操作指南

第七阶段已更新[数据库模式、增量传输、加密及容量限制](finance-phase7.md)。下面保留主备基础操作。

本版本增加同月多文件入账、单机常驻写入队列和两台业务机自动切换。全部复用账套内的制单、复核、审计身份和离线算法。可在不连接大模型或公网的情况下运行。测试范围和实测数据见[联合验收](ha-acceptance.md)。

## 选择运行方式

| 场景 | 入口 | 写入方式 |
| --- | --- | --- |
| 本机一次导入多份同月凭证 | `ledger import-batch` | 同一身份的一笔完整业务，所有文件一起成功或一起回滚 |
| 本机多个客户端同时提交 | `finance-ha local` 和 `finance-ha run` | 常驻队列串行写库，每组一次事务，各请求独立校验身份并设置保存点 |
| 两台业务机自动接管 | `finance-ha witness`、`node` 和 `run` | A、B 各用本地镜像，独立仲裁服务保存权威账库和唯一有效任期 |

两台业务机都必须能访问同一个独立仲裁服务。它保存完整财务数据，必须放在具有相应保密能力的独立故障域。它不可用时暂停写入。只有两台机器且没有独立仲裁时，可继续使用[第五阶段快照与人工恢复](resilience-workflow.md)。禁止同时启动两套独立仲裁或把 SQLite 放在共享盘上供多机写入。

## 单机上手

在项目根目录使用 PowerShell。演示路径须未被占用。已有账套使用自己的路径，跳过初始化。

```powershell
$w = ".\.venv\Scripts\warden.exe"
$ex = ".\src\warden_agent\finance\examples"
& $w payroll --db .\demo.db --book demo init --keys .\demo-keys --maker 甲 --reviewer 乙 --auditor 丙
& $w finance-ops --db .\demo.db check
```

准备好同月份且各自能独立借贷平衡的 CSV 或 XLSX 后，可运行下面的命令。示例中的两份文件名需换成实际输入。每批 1 至 128 份，凭证号相同且内容相同沿用原编号，内容冲突会回滚全批。整批记一次入账事件并统一刷新风险记录。需逐份保留审计事件时使用单份导入。

```powershell
& $w ledger --db .\demo.db --book demo --key .\demo-keys\maker.key import-batch --journal .\第一份.csv .\第二份.csv
```

要接收并发请求，在一个终端启动单机写入服务。不要再让其它进程绕过队列直接写同一个文件。服务只监听本机回环地址。

```powershell
& $w finance-ha local --db .\demo.db --port 8710
```

另开终端，提交随包的模拟工资表。此处使用的请求编号应随业务请求持久保存。

```powershell
$w = ".\.venv\Scripts\warden.exe"
$ex = ".\src\warden_agent\finance\examples"
& $w finance-ha run --nodes http://127.0.0.1:8710 --cluster local --book demo --key .\demo-keys\maker.key --request-id demo-sep-salary --operation submit --month 2026-09 --csv "$ex\payroll_ready.csv"
Invoke-RestMethod -Uri http://127.0.0.1:8710/status
```

合批等待窗口默认 8 毫秒，单批最多 32 条，队列最多等待 64 条，可通过 `--window-ms`、`--batch-size`、`--capacity` 调整。队满返回 429。窗口从本组最早请求入队算起，写入线程还在忙时仍可能排队。服务端提交完成后才返回成功。各请求因权限或业务数据被拒绝时只回滚该请求，存储错误会使整组失败。队列在内存中，进程退出可能丢失未确认请求，调用方必须保留原始内容和编号。

单机默认沿用现有日志模式。SQLite 同一时刻只有一个写入者，WAL 可减少读写互相阻塞。[SQLite 官方文档](https://www.sqlite.org/wal.html)披露了 WAL 重置问题。对启用 WAL 的多连接环境，先核实实际运行库使用 3.51.3 或更新版本，或已带对应修复的分支，例如 3.44.6、3.50.7。检查命令会根据版本号提示，不能识别所有厂商补丁。不要在业务流量中切换日志模式。

## 双机部署

### 1. 确定初始数据

暂停原有账库所有写入和自动任务，核对工资、回单、凭证和待交付数。旧库如有未交付导出，先按第五阶段流程补交。制作独立快照，另行保存原始摘要和清单。快照包含所有账套。下方命令假定使用上述演示账套。

```powershell
$w = ".\.venv\Scripts\warden.exe"
$manifest = & $w finance-ops --db .\demo.db snapshot --output .\seed.db | ConvertFrom-Json
$manifest.sha256
```

将快照和经独立渠道核对的 SHA256 带到仲裁机。每台机器都应使用相同版本的 Warden，准备本机的服务证书、私钥和内部 CA 文件。以下域名、文件路径和证书是部署占位值。根地址中的主机名要与证书一致。每个 PowerShell 窗口先设置 `$w = ".\.venv\Scripts\warden.exe"`。

```powershell
$expected = Read-Host "原机保存的快照 SHA256"
$init = & $w finance-ha init --snapshot .\seed.db --sha256 $expected --state .\witness.db --secret .\node.secret | ConvertFrom-Json
$init.cluster
```

保存返回的 32 位集群编号。初始化只创建新文件，在新账库内加上集群标记，所以初始集群摘要与原快照摘要不同。原账库不会自动停止或锁定，切换期间由管理员隔离，启用集群后继续禁止旧入口写入。将 `node.secret` 仅安全提供给 A、B 两台受信任的服务节点。它能访问整库，绝不能发给普通用户。账套个人凭据只留给对应人员。限制操作系统目录权限、服务网络来源和日志访问，镜像、回执与仲裁库均含敏感信息。

### 2. 启动服务

独立仲裁机运行下列命令。单一实例使用本地持久磁盘，默认租约 6 秒。给仲裁机、A、B 分别配置证书，严格限制监听网卡和允许访问的地址。

```powershell
& $w finance-ha witness --state .\witness.db --secret .\node.secret --bind witness.example.internal --port 8740 --cert .\server.pem --tls-key .\server.key --ttl 6
```

两台业务机分别运行下列命令。A 使用 A 和自己的本地目录，B 将节点编号换成 B 并使用 B 机专用的空目录。每个目录只给一个进程使用，不能与仲裁目录混用。如果希望 A 先接管，等 A 获得主角色再启动 B。

```powershell
$cluster = Read-Host "集群编号"
$name = "A"
$server = "a.example.internal"
& $w finance-ha node --node $name --directory .\replica --cluster $cluster --witness https://witness.example.internal:8740 --secret .\node.secret --ca .\ca.pem --bind $server --port 8750 --cert .\server.pem --tls-key .\server.key --poll 0.5
```

通过 `GET /status` 检查角色、任期、版本、摘要和队列。正常时一个 primary，一个 standby，空闲后 revision 和 digest 一致。isolated 表示尚未确认提交权或同步失败。状态反映最近一次检测，不能据此绕开提交时的复核。监控 queue.queued、rejected、largest、failed、image_bytes 和版本差异，队列成功数表示回调已返回，业务结果仍以用户收到的回执为准。状态端点无个人凭据校验，应仅在受控内网开放。

### 3. 客户端固定列出两个地址

```powershell
$cluster = Read-Host "集群编号"
$nodes = @("https://a.example.internal:8750", "https://b.example.internal:8750")
& $w finance-ha run --nodes $nodes --cluster $cluster --ca .\ca.pem --book demo --key .\demo-keys\maker.key --request-id demo-sep-review-01 --operation review --month 2026-09
```

只对可信服务端提供个人凭据。跨机必须使用 HTTPS，默认验证系统信任链，也可通过 `--ca` 指定内部 CA。客户端会在连接错误、过载或主机不可用时轮换节点，默认重试预算 20 秒，可用 `--timeout` 调整。超时意味着提交结果未确认。再次发起时，务必保留原身份、编号、操作、参数和 CSV 原始字节，切勿另起编号。账套、人员、岗位和请求编号共同定位回执。同号不同内容会被拒绝，同号重试返回原始业务结果，包括原来的“新建”标志。要看最新报表，使用新的请求编号。

| `--operation` | 附加参数 | 用途 |
| --- | --- | --- |
| submit | `--month`、`--csv` | 提交工资试算 |
| approve、replay | `--batch` | 审批或历史重算 |
| reconcile | `--batch`、`--csv` | 核对银行回单 |
| post-payroll | `--batch`、`--date` | 已对账工资生成本地凭证 |
| import | `--csv` | 导入正式手工凭证 |
| review、report、audit、request-close | `--month` | 查阅、审计或申请月结 |
| close | `--month`、`--digest` | 复核人确认摘要并结账 |

第七阶段已将服务入口的单份 CSV 上限调整为 16 MiB。角色权限沿用[工资流程](payroll-workflow.md)和[凭证流程](ledger-workflow.md)。服务不让客户端指定服务端路径，不执行银行支付，也不接管所有旧 CLI 操作。ERP、XLSX、导出、规则维护等未列出的操作不走双机接口，不能在节点镜像上另跑本地写入命令。

### 4. 故障处理与容量边界

- 主机退出或失去仲裁后，备机先同步权威版本并复核磁盘镜像，再在原租约到期后竞争新任期。旧主重启使用新的实例标识，跟随现任主机，不主动抢回。提交时仲裁端核对实例、任期、有效期、基础版本和摘要。业务数据与请求回执在同一镜像里提交。
- 失去仲裁时，先恢复原仲裁服务和原存储。不要重跑 init 或把旧备份当作最新仲裁库。发现时钟回拨时会撤销租约，在时间追上之前停止授予提交权。若仲裁库永久丢失，隔离全部旧进程，核对离线备份、各节点镜像与业务回执后另行制定恢复方案。本版不能自动重建丢失的仲裁历史。
- 节点目录损坏时拒绝自动回退。保全故障目录，核实仲裁库及另一节点后使用全新本地目录重新同步。两端本地只保留当前有效镜像，不能代替历史备份。制定独立的离线备份策略，并在维护窗口验证可恢复性。
- 第七阶段优先传输变更页，必要时回退完整镜像。默认镜像上限 256 MiB，含所有历史回执。接近上限前须安排扩容或迁移，持续监测文件大小及同步耗时。业务处理和镜像校验耗时超过租期会导致提交被拒绝。按实测最慢批次、网络和磁盘延迟设置租期，轮询周期要明显小于租期。真实故障切换时间还取决于连接超时和在途请求。
- 演练工具只在本机临时目录内使用模拟账套和回环端口。执行 `.\.venv\Scripts\python.exe -B scripts/finance_failover.py --tls` 可复验自动接管、旧主回归、仲裁故障和恢复。
