# 雨水井点图层修复工具

雨水井点 Point Shapefile 图层损坏后，养护员仍需凭补测表上的**原记录号**找井。
本服务用 FastAPI 提供修复页：上传 `.shp` / `.shx` / `.dbf` 三件套，按 `.shx`
逐条定位几何记录并核对**记录号、形状类型、内容长度**，可修复的坏记录以
**Null Shape 占住原记录槽**，后续好点原样保留，`.dbf` 属性行与删除标记
（`*`）完全不动；文件级损坏则说明原因并拒绝导出。

## 修复与拒绝规则

### 逐条修复（记录级损坏 → Null Shape 占位）
- 记录头内容长度与索引登记长度不符；
- 记录号与按顺序应有的记录号不符；
- 形状类型非法，或点形状（Point=1 / PointM=21 / PointZ=11）的内容长度与类型不符；
- 记录被截断（记录头不完整、内容越过 `.shp` 物理结尾、起点已在文件外）。

占位记录保持原记录号，内容仅 4 字节 Null Shape；网页列出**不能恢复的原记录号及原因**。

### 拒绝导出（文件级损坏，HTTP 422，返回中文原因）
- `.shp` / `.shx` 魔数不是 9994，或版本号不是 1000；
- `.shp` 与 `.shx` 形状类型不一致；
- 索引物理长度与头声明不符、索引条目截断（不足 8 字节）；
- 索引条目偏移倒序或重叠、落入文件头、长度非法；
- `.dbf` 头/表体截断、字段描述区缺 `0x0D` 结束标记、表尾结构异常；
- 索引条目数与 `.dbf` 记录数不符。

### 常量内存
上传分块落盘；修复全程以 64 KiB 为单位流式读写，只保留上一条索引条目与
当前记录状态，**服务端内存占用不随记录数增长**（实测见文末）。修复完成后
重读成品自检：新索引每条偏移/长度必须与重建后的几何文件逐条吻合，否则报错。

## 双卷存储与热切换（值班运维）

服务同时挂载**主卷 / 备用卷**两个存储卷，进程全程不重启：

- **热切换**：修复页顶部或 `POST /api/volumes/switch` 切换当前卷；切换前对目标卷
  做真实写探针（8 KiB 写入 + fsync），不可写时返回中文原因（权限不足 / 只读 /
  剩余空间不足等）并保持当前卷。切换后新作业的工作文件与成品都落在所选卷。
- **ENOSPC 续办**：作业在某卷修复/打包时写满（ENOSPC），自动改到其余卷
  （当前活动卷优先）重跑修复+打包，**原请求照常返回修复结果与完整 ZIP 下载链接，
  用户无需重传**；源卷上的输入与半成品随即清除。
- **全部卷写不成**：作业返回 507 与逐卷失败原因，半成品一律清除，下载链接 404。
- **半包不可见**：ZIP 先写 `*.zip.part` 临时文件再原子改名发布，任何时刻都
  下载不到半个包。
- **保留期保护**：作业查找跨全部卷，切换不影响已完成作业，保留期内原链接始终
  下载同一份 ZIP；下载前先打开文件句柄并登记活跃下载，清理任务跳过下载中的
  作业，正在传输的包保证完整传完。

相关接口：

| 接口 | 说明 |
| --- | --- |
| `GET /api/volumes` | 各卷容量、可写性、当前卷 |
| `POST /api/volumes/switch` | 切换当前卷，body `{"target": "primary"\|"standby"}`；失败 422 并给出原因 |
| `POST /api/repair` | 响应新增 `volume`（成品所在卷）与 `fallback`（ENOSPC 续办信息，无续办为 null） |

环境变量：`REPAIR_PRIMARY_DIR`（主卷目录，兼容旧的 `REPAIR_JOB_DIR`）、
`REPAIR_STANDBY_DIR`（备用卷目录）、`REPAIR_ACTIVE_VOLUME`（初始卷）、
`REPAIR_JOB_TTL`（成品保留秒数，默认 3600）。

### 限容卷复现（Docker Compose）

`docker-compose.yml` 把两个卷挂成 **tmpfs 限容卷**（主卷 16 MiB / 备用卷 64 MiB，
`size` 即硬上限，写满内核直接返回 ENOSPC），并赋予 `SYS_PTRACE` 以便容器内
strace 观察系统调用；镜像内预装 `strace`、`procps`。生产部署把这两段 tmpfs
换成 named volume 或 bind mount 到各自独立分区即可，代码无需改动。

一键复现脚本（构建、切换、ENOSPC 续办、strace 取证、同 PID 核对全覆盖）：

```bash
scripts/demo_volume_failover.sh
```

脚本流程：启动限容卷服务 → 记录服务进程 PID → 上传井点样件落主卷 → 切备用卷
（新作业落备用卷）→ 切回 → 挂 strace 后上传 10 万点大样件（in+成品约 15 MiB，
16 MiB 主卷在 ZIP 打包阶段写满）→ 同一 PID 的 strace 日志中出现
`write(...) = -1 ENOSPC` → 原请求返回 200 与完整 ZIP 链接（成品落备用卷，
主卷无半包残留）→ 旧链接换卷前后 sha256 一致 → 主卷填满时切回失败并给出中文
原因 → 双卷皆满时作业 507 且无残留 → 腾出空间切回主卷 → 核对 PID 与
RestartCount 全程不变。

## 目录结构

```
app/
  shapefile_repair.py   流式修复核心（无第三方依赖）
  volumes.py            双卷管理：热切换、写探针、跨卷作业定位
  main.py               FastAPI 路由：上传、修复、ENOSPC 续办、卷切换、ZIP 流式下载
  static/index.html     单页前端（卷状态/切换、拖拽上传、结果与拒绝原因展示）
samples/
  generate_samples.py  样例生成器（纯标准库的最小 Shapefile/dBASE 写入器）
  data/                 生成结果（.gitignore 忽略，容器内自动生成）
scripts/
  make_big_sample.py    生成指定条数的井点大三件套（复现写满用）
  demo_volume_failover.sh  限容卷 + ENOSPC 续办 + strace 取证一键复现
tests/
  test_repair.py        修复核心与 HTTP 全链路（含 3 万条常量内存验证）
  test_volumes.py       双卷：热切换、ENOSPC 续办、双卷皆满 507、下载保护
Dockerfile / docker-compose.yml / requirements.txt
```

## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器构建时自动在 `samples/data/` 生成样例；主卷 `/data/jobs`（16 MiB tmpfs
限容）与备用卷 `/data/jobs-standby`（64 MiB tmpfs 限容）用于复现写满场景，
结果保留 1 小时后自动清理。

### 本地运行

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python samples/generate_samples.py samples/data   # 生成样例
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 样例说明（samples/data/）

| 目录 | 内容 | 预期结果 |
| --- | --- | --- |
| `good/` | 6 个井点，第 4 行属性带删除标记 | 全部通过，几何逐字节不变 |
| `middle_bad/` | 第 3 点形状类型与长度损坏 | 第 3 条 Null 占位，其余好点保留 |
| `tail_truncated/` | `.shp` 尾部 2 条记录被截断 | 第 5、6 条 Null 占位 |
| `bad_magic/` | `.shp`/`.shx` 头魔数被破坏 | 拒绝导出并说明魔数错误 |
| `bad_overlap/` | 索引第 4 条偏移倒序（测试用） | 拒绝导出 |
| `dbf_truncated/` | 属性表尾部截断（测试用） | 拒绝导出 |

下载产物为 ZIP，内含同名 `.shp` / `.shx` / `.dbf` 三件套。

## 实测结果（本机 Python 3.11，uvicorn 实跑）

- 24 项 pytest 全部通过；HTTP 端到端：完好 200、中间坏点/尾部截断 200 且
  报告正确记录号、魔数错误/索引倒序/属性表截断均 422 并返回中文原因。
- 成品 ZIP 独立重读：6 条记录的索引偏移与长度与几何文件逐条吻合，
  文件头长度字段与物理长度一致，`.dbf` 第 4 行删除标记 `*` 保留。
- 常量内存（tracemalloc 峰值 Python 堆）：
  - 1,000 条：51.7 KiB；10,000 条：139.5 KiB；30,000 条：139.5 KiB
  - 峰值不随记录数增长。
- 双卷实测（主卷为 64 MiB tmpfs `/dev/shm` + filler 限容，备用卷在磁盘，
  服务全程同一 PID 308，strace 取证）：
  - 热切换主 ⇄ 备用即时生效，新作业落在所选卷；目标卷不可写时返回
    「权限不足，无法写入」等原因并保持当前卷；
  - 主卷预留 16.3 MB 时上传 10 万点样件（in+成品 15.4 MB，ZIP 2.1 MB）：
    strace 记录到 PID 308 对主卷 `wells_repaired.zip.part` 的
    `write(...) = -1 ENOSPC`，随后同一 PID 在备用卷重开同名包；
    原请求返回 200 与完整 ZIP 链接，主卷无半包残留；
  - 主备卷都写不成时返回 507 与逐卷原因，两卷无任何作业残留，构造链接 404；
  - 保留期内换卷前后旧链接 sha256 一致；300 KB/s 限速下载完整传完。

## 已知边界（余项）

- 仅支持点族图层（Point / PointM / PointZ）；线、面图层不在范围内。
- `.dbf` 按 dBASE III/IV/VFP 常见结构校验，不解析备忘录（`.fpt`）等附属文件。
- 输出保留原文件头的包围盒（bbox）字段，不按保留点重算；包围盒可能略大于实际数据范围，不影响记录定位与重读。
- 上传落盘阶段卷写满无法替用户续传（上传流不可重放），返回 507 并提示换卷后
  重传；进入修复/打包阶段后的 ENOSPC 均可自动续办，无需重传。
- 续办只保证作业成品完整落卷，不改动"当前卷"指针：值班员仍应在页面切换当前卷，
  避免后续作业反复触发续办。
- 本环境无 Docker 守护进程，Compose 配置与复现脚本经静态核对；上述实测以
  本机 tmpfs 限容 + uvicorn 实跑等价完成，容器内复现步骤见
  `scripts/demo_volume_failover.sh`。
