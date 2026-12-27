# 第七阶段财务存储、增量容灾与安全操作

[联合验收](finance-phase7-acceptance.md) · [分阶段待办](finance-backlog.md) · [主备部署基础](ha-workflow.md)

## 先选运行方式

| 需要 | 启动方式 | 并发与故障边界 |
| --- | --- | --- |
| 本机离线、少量多人提交 | `finance-ha local` 或 `ledger import-batch` | SQLite 串行写，合批减少争锁和事务次数 |
| 多账套同时写 | `finance-pg serve` | PostgreSQL 原生关系表，每次请求使用独立连接和事务。同账套按事务锁串行，跨账套并行 |
| 现有 SQLite 双机主备 | `finance-ha witness` 加两套 `finance-ha node` | 单主、独立仲裁、分页传输、受控接管 |

这三种入口不能同时独立写同一批会计数据。PostgreSQL 连接目标由运维配置，主备镜像协议只服务 SQLite。PostgreSQL 的复制、主选举、同步提交到备机和历史时间点恢复需另行部署并验收。所有模式均可脱离大模型运行。

以下为项目根目录的 PowerShell 示例。已有虚拟环境用 `$w = ".\.venv\Scripts\warden.exe"`。安装 wheel 时，PG 服务额外需要 `postgres` 可选依赖。测试过的组合见验收记录。选择支持 `sqlite3.Connection.serialize` 和 `deserialize` 的 Python，生产使用 WAL 前应核实[SQLite 官方修复](https://www.sqlite.org/wal.html)。

## PostgreSQL 并行入口

管理员预先配置 `WARDEN_FINANCE_PG_DSN`，由本地密钥管理或进程环境安全注入。请勿把含口令的连接串保存在命令历史、仓库或日志。示例使用由管理员预置的 libpq 服务名，远程数据库连接应单独配置证书验证。服务证书负责客户端至 Warden 的链路。

```powershell
$w = ".\.venv\Scripts\warden.exe"
$env:WARDEN_FINANCE_PG_DSN = "service=finance_internal"
& $w finance-pg --schema company_finance init --book demo --maker 甲 --reviewer 乙 --auditor 丙 --keys .\demo-keys
& $w finance-pg --schema company_finance check
& $w finance-pg --schema company_finance serve --port 8760 --connections 12
```

使用单独的数据库角色和专用模式。新建账套会创建三份个人密钥，应立即按岗位分开保管。重复建账和指定已有凭据目录都会失败。跨机监听需额外指定 `--bind`、`--cert`、`--tls-key`，仅受信网络可访问。每个服务实例的并发连接限额默认为 12，范围 1 至 128，超过应用连接上限返回 429。HTTP 线程和数据库自身的连接数也会影响实际吞吐。

在第二个终端向服务提交示例。共享参数和支持的操作见[业务命令表](ha-workflow.md)。相同请求编号必须对应同一账套、身份、操作和内容。

```powershell
$w = ".\.venv\Scripts\warden.exe"
& $w finance-ha run --nodes http://127.0.0.1:8760 --cluster postgres --book demo --key .\demo-keys\maker.key --request-id demo-202609-salary --operation submit --month 2026-09 --csv .\src\warden_agent\finance\examples\payroll_ready.csv
```

### 从现有 SQLite 迁移

先暂停旧账库写入，完成所有待交付任务并核实审计记录。以下示例使用全新的目标模式，不要先向该模式执行 `init`。在原机保管独立的快照摘要和回退副本，保护好暂存区。

```powershell
$manifest = & $w finance-ops --db .\source.db snapshot --output .\frozen.db | ConvertFrom-Json
& $w finance-pg --schema migrated_finance migrate --snapshot .\frozen.db --sha256 $manifest.sha256
& $w finance-pg --schema migrated_finance check
```

支持独立的本地 SQLite 财务快照。拒绝集群镜像、摘要不匹配、待交付任务、已有业务和无关表。迁移按模式核对表结构、复制数据、逐行复查、续接序列并校验业务与审计链。异常时回滚写入，空模式结构可能保留。原个人密钥及外部交付文件需分开迁移。先在隔离环境试迁，目标未接收新写入前可以切回原库。发生新写入后须先停写并对账，禁止直接切回旧快照。

## SQLite 加密主备

按[第六阶段操作指南](ha-workflow.md)准备一致快照，以下示例演示在新集群启用落盘加密。先创建独立密钥，使用不同权限控制通信、存储和归档三类密钥。

```powershell
& $w finance-vault keygen --output .\storage.key
& $w finance-vault keygen --output .\archive.key
$init = & $w finance-ha init --snapshot .\frozen.db --sha256 $manifest.sha256 --state .\witness.db --secret .\node.secret --storage-key .\storage.key | ConvertFrom-Json
$cluster = $init.cluster
& $w finance-ha witness --state .\witness.db --secret .\node.secret --storage-key .\storage.key --port 8740
```

A、B 的 `finance-ha node` 命令同样须附带 `--storage-key`。每个节点重启时使用自己原先的密钥和专用目录。仲裁状态、权威 SQLite 镜像、缓存差量和节点文件经 AES-GCM 认证加密。未指定密钥时保留原有明文模式。不同加密模式的节点会隔离，不能直接给旧库追加参数就地转换。版本、文件名、长度、时间和摘要等元数据仍可能可见。仲裁服务和业务节点能接触明文，仍要控制服务账号、内存、备份和文件系统权限。

- 每次变更比较 4 KiB 页，修改页携带基础及目标长度和 SHA256。仲裁端复原后执行完整性检查，在提交事务再次核验任期、过期时间与基础版本。缓存与权威版本一起提交。
- 备机可一次追多个版本。历史最多保留 32 次变更且不超过 96 MiB。首次拉取、版本断档或差量较大时传完整镜像。无效增量会使节点隔离，下一轮重取权威完整镜像，复核通过后才可接管。传输采用增量，节点仍需在内存还原整库、执行校验并完整落盘。
- 每份镜像默认上限 256 MiB。启动前可统一设置 `$env:WARDEN_FINANCE_MAX_IMAGE_MIB = "512"`，允许 64 至 768 的整数。该值只约束单份还原数据，进程工作集可能为其数倍。所有主备、仲裁、归档进程应一致。升级协议应在维护窗口停写，先做归档和恢复核验，整组升级后再开放。
- 单份 CSV 上限 16 MiB。服务端分块解码后通过内存读取工资、回单与凭证，未将上传内容写入临时 CSV。超过 2 MiB 的请求体和未知长度请求最多同时处理 3 份。超限 413、过载 429、未确认提交 503。超时需携原编号重试。
- 通过 `GET /status` 查看 `image_bytes`、`max_image_bytes`、`storage_encrypted`、`sync`，统计随进程重启清零。差量字节数指应用层有效载荷，未含 Base64、HTTP 或 TLS。监控历史回执增长、磁盘余量、总内存及续租延迟，按真实业务最慢提交配置租约。仲裁不可用仍暂停写入。

## 加密文件和多代归档

```powershell
& $w finance-vault encrypt --key .\archive.key --input .\frozen.db --output .\frozen.enc --context demo-snapshot
& $w finance-vault keygen --output .\new.key
& $w finance-vault rekey --key .\archive.key --new-key .\new.key --input .\frozen.enc --output .\rotated.enc --context demo-snapshot
& $w finance-vault decrypt --key .\new.key --input .\rotated.enc --output .\verified-copy.db --context demo-snapshot
& $w finance-archive save --state .\witness.db --storage-key .\storage.key --cluster $cluster --archive-key .\archive.key --output .\generation-001.wfa
& $w finance-archive check --input .\generation-001.wfa --cluster $cluster --archive-key .\archive.key --min-revision 0
& $w finance-archive extract --input .\generation-001.wfa --cluster $cluster --archive-key .\archive.key --min-revision 0 --output .\offline-review.db
```

各输出都要求新文件名。先取一致快照，再加密静态文件。文件换钥不修改活动仲裁库。每代归档独立命名，最低版本号应取自单独保管的可信记录。归档核查只在内存解密，提取会产生明文副本，供隔离核查。未配置自动计划、异地传送或自动回滚。密钥文件独立保管，务必验证备份密钥可用。保留源文件，明文原件的清理与保留依企业制度另行处理。
