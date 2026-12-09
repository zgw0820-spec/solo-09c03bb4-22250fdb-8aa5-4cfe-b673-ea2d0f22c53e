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

## 目录结构

```
app/
  shapefile_repair.py   流式修复核心（无第三方依赖）
  main.py               FastAPI 路由：上传、修复、作业状态、ZIP 流式下载
  static/index.html     单页前端（拖拽上传、结果与拒绝原因展示）
samples/
  generate_samples.py  样例生成器（纯标准库的最小 Shapefile/dBASE 写入器）
  data/                 生成结果（.gitignore 忽略，容器内自动生成）
tests/test_repair.py    13 项 pytest（含 3 万条常量内存验证与 HTTP 全链路）
Dockerfile / docker-compose.yml / requirements.txt
```

## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器构建时自动在 `samples/data/` 生成样例并挂载为只读卷；作业目录使用
命名卷 `repair_jobs`，结果保留 1 小时后自动清理。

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

- 13 项 pytest 全部通过；HTTP 端到端：完好 200、中间坏点/尾部截断 200 且
  报告正确记录号、魔数错误/索引倒序/属性表截断均 422 并返回中文原因。
- 成品 ZIP 独立重读：6 条记录的索引偏移与长度与几何文件逐条吻合，
  文件头长度字段与物理长度一致，`.dbf` 第 4 行删除标记 `*` 保留。
- 常量内存（tracemalloc 峰值 Python 堆）：
  - 1,000 条：51.7 KiB；10,000 条：139.5 KiB；30,000 条：139.5 KiB
  - 峰值不随记录数增长。

## 已知边界（余项）

- 仅支持点族图层（Point / PointM / PointZ）；线、面图层不在范围内。
- `.dbf` 按 dBASE III/IV/VFP 常见结构校验，不解析备忘录（`.fpt`）等附属文件。
- 输出保留原文件头的包围盒（bbox）字段，不按保留点重算；包围盒可能略大于实际数据范围，不影响记录定位与重读。
- 本环境无 Docker 守护进程，Compose 文件已通过 YAML 与配置核对，
  未做真实容器构建；本地以 uvicorn 完成等价实测。
