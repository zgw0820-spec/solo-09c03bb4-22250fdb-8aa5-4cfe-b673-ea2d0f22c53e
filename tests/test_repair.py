"""修复核心与 HTTP 接口的端到端测试。

覆盖：完好样例、中间坏点占位、尾部截断、魔数错误、索引重叠/倒序、
属性表截断、索引与属性行数不符，以及大文件常量内存验证和 API 全链路。
"""

from __future__ import annotations

import io
import struct
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "samples"))

from app.main import app  # noqa: E402
from app.shapefile_repair import RepairError, repair_shapefile  # noqa: E402
from generate_samples import WELLS, generate_all  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples" / "_pytest_samples"


@pytest.fixture(scope="module", autouse=True)
def _samples():
    generate_all(str(SAMPLES))
    yield


@pytest.fixture()
def work(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    return tmp_path, out


def _triplet(case: str):
    d = SAMPLES / case
    return str(d / "wells.shp"), str(d / "wells.shx"), str(d / "wells.dbf")


def _run(case: str, tmp_path: Path):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    shp, shx, dbf = _triplet(case)
    return repair_shapefile(
        shp, shx, dbf,
        str(out / "wells.shp"), str(out / "wells.shx"), str(out / "wells.dbf"),
    ), out


def _read_records(shp_path: str):
    """独立重读输出 .shp，返回 (记录号, 内容长度字, 形状类型, 原始头) 列表。"""
    with open(shp_path, "rb") as f:
        data = f.read()
    assert len(data) >= 100
    assert struct.unpack(">I", data[0:4])[0] == 9994
    assert int.from_bytes(data[24:28], "big") * 2 == len(data)
    records, pos = [], 100
    while pos < len(data):
        rec_no, content_words = struct.unpack(">ii", data[pos:pos + 8])
        shape_type = struct.unpack("<i", data[pos + 8:pos + 12])[0]
        records.append((rec_no, content_words, shape_type))
        pos += 8 + content_words * 2
    assert pos == len(data)
    return records


def test_good_case_passes_through(tmp_path):
    result, out = _run("good", tmp_path)
    assert result.record_count == 6
    assert result.issues == []
    assert result.verified is True
    records = _read_records(str(out / "wells.shp"))
    assert [r[0] for r in records] == [1, 2, 3, 4, 5, 6]
    assert all(r[1] == 10 and r[2] == 1 for r in records)
    # 输出与输入几何逐字节一致（好点原样保留）
    assert (out / "wells.shp").read_bytes() == (SAMPLES / "good" / "wells.shp").read_bytes()
    # dbf 原样（含第 4 行删除标记 *）
    dbf = (out / "wells.dbf").read_bytes()
    header_len = struct.unpack("<H", dbf[8:10])[0]
    record_len = struct.unpack("<H", dbf[10:12])[0]
    assert dbf[header_len + 3 * record_len: header_len + 3 * record_len + 1] == b"*"
    assert dbf[header_len: header_len + 1] == b" "  # 首行未删除


def test_middle_bad_record_becomes_null_and_later_points_kept(tmp_path):
    result, out = _run("middle_bad", tmp_path)
    assert result.record_count == 6
    assert len(result.issues) == 1
    assert result.issues[0].record_number == 3
    assert "长度" in result.issues[0].reason or "类型" in result.issues[0].reason
    records = _read_records(str(out / "wells.shp"))
    assert [r[0] for r in records] == [1, 2, 3, 4, 5, 6]
    # 第 3 条变成 Null（类型 0，内容 2 字）
    assert records[2] == (3, 2, 0)
    # 后面的好点坐标原样：按输出实际布局定位第 4 条
    offset = 100 + 28 * 2 + 12  # 前两条各 28 字节，第 3 条 Null 占 12 字节
    with open(out / "wells.shp", "rb") as f:
        f.seek(offset + 8)
        st, x, y = struct.unpack("<idd", f.read(20))
    assert (st, x, y) == (1, WELLS[3][1], WELLS[3][2])
    # dbf 未动
    assert (out / "wells.dbf").read_bytes() == (SAMPLES / "middle_bad" / "wells.dbf").read_bytes()


def test_tail_truncation_fills_nulls_but_keeps_leading_good_points(tmp_path):
    result, out = _run("tail_truncated", tmp_path)
    assert result.record_count == 6
    numbers = sorted(i.record_number for i in result.issues)
    assert numbers == [5, 6]
    assert all("截断" in i.reason for i in result.issues)
    records = _read_records(str(out / "wells.shp"))
    assert records[4] == (5, 2, 0) and records[5] == (6, 2, 0)
    assert records[0][2] == 1 and records[3][2] == 1
    # 索引与几何完全吻合（由 _verify_repair 自检，这里再独立核对一次）
    shx = (out / "wells.shx").read_bytes()
    assert int.from_bytes(shx[24:28], "big") * 2 == len(shx)
    cursor = 100
    for i in range(6):
        off, length = struct.unpack(">ii", shx[100 + i * 8: 108 + i * 8])
        assert off * 2 == cursor
        assert length == records[i][1]
        cursor += 8 + length * 2
    assert cursor == (out / "wells.shp").stat().st_size


def test_bad_magic_is_rejected(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    shp, shx, dbf = _triplet("bad_magic")
    with pytest.raises(RepairError, match="魔数"):
        repair_shapefile(shp, shx, dbf,
                         str(out / "w.shp"), str(out / "w.shx"), str(out / "w.dbf"))
    assert not any(out.iterdir())  # 拒绝时不产出任何文件


def test_overlapping_index_is_rejected(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    shp, shx, dbf = _triplet("bad_overlap")
    with pytest.raises(RepairError, match="倒序|重叠"):
        repair_shapefile(shp, shx, dbf,
                         str(out / "w.shp"), str(out / "w.shx"), str(out / "w.dbf"))


def test_truncated_dbf_is_rejected(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    shp, shx, dbf = _triplet("dbf_truncated")
    with pytest.raises(RepairError, match="截断"):
        repair_shapefile(shp, shx, dbf,
                         str(out / "w.shp"), str(out / "w.shx"), str(out / "w.dbf"))


def test_record_count_mismatch_rejected(tmp_path):
    # 复制 good，然后改 .dbf 头中的记录数
    dbf_path = tmp_path / "wells.dbf"
    dbf_path.write_bytes((SAMPLES / "good" / "wells.dbf").read_bytes())
    with open(dbf_path, "r+b") as f:
        f.seek(4)
        f.write(struct.pack("<I", 5))
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(RepairError, match="行数不符"):
        repair_shapefile(
            str(SAMPLES / "good" / "wells.shp"),
            str(SAMPLES / "good" / "wells.shx"),
            str(dbf_path),
            str(out / "w.shp"), str(out / "w.shx"), str(out / "w.dbf"),
        )


def test_shx_truncation_rejected(tmp_path):
    shx_path = tmp_path / "wells.shx"
    raw = (SAMPLES / "good" / "wells.shx").read_bytes()
    shx_path.write_bytes(raw[:-4])  # 砍掉半个索引条目
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(RepairError, match="截断|整数倍"):
        repair_shapefile(
            str(SAMPLES / "good" / "wells.shp"), str(shx_path),
            str(SAMPLES / "good" / "wells.dbf"),
            str(out / "w.shp"), str(out / "w.shx"), str(out / "w.dbf"),
        )


def test_shape_type_mismatch_between_shp_and_shx_rejected(tmp_path):
    shx_path = tmp_path / "wells.shx"
    raw = bytearray((SAMPLES / "good" / "wells.shx").read_bytes())
    raw[32:36] = struct.pack("<i", 11)  # 索引自称 PointZ
    shx_path.write_bytes(raw)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(RepairError, match="形状类型不一致"):
        repair_shapefile(
            str(SAMPLES / "good" / "wells.shp"), str(shx_path),
            str(SAMPLES / "good" / "wells.dbf"),
            str(out / "w.shp"), str(out / "w.shx"), str(out / "w.dbf"),
        )


def test_partial_middle_record_is_nulled_while_survivors_kept(tmp_path):
    """第 4 条记录只写入一半字节：该条占位 Null，其后好点照留。"""
    good = SAMPLES / "good"
    shp = bytearray((good / "wells.shp").read_bytes())
    # 第 4 条起点 100 + 3*28 = 184；保留记录头但砍掉内容后 10 字节，并截掉后续物理字节
    cut = 184 + 18
    damaged = tmp_path / "wells.shp"
    damaged.write_bytes(bytes(shp[:cut]))
    out = tmp_path / "out"
    out.mkdir()
    result = repair_shapefile(
        str(damaged), str(good / "wells.shx"), str(good / "wells.dbf"),
        str(out / "wells.shp"), str(out / "wells.shx"), str(out / "wells.dbf"),
    )
    assert sorted(i.record_number for i in result.issues) == [4, 5, 6]
    records = _read_records(str(out / "wells.shp"))
    assert records[:3] == [(1, 10, 1), (2, 10, 1), (3, 10, 1)]
    assert all(r[2] == 0 for r in records[3:])


def test_point_m_layer_is_supported(tmp_path):
    """PointM（类型 21，14 字）图层：坏记录占位、好点保留。"""
    d = tmp_path / "pm"
    d.mkdir()
    recs = []
    for i in range(4):
        recs.append(struct.pack(">ii", i + 1, 14) + struct.pack("<iddd", 21, 121.0 + i, 31.0 + i, float(i)))
    broken = bytearray(recs[1])
    broken[4:8] = struct.pack(">i", 30)
    recs[1] = bytes(broken)
    body = b"".join(recs)
    hdr = (struct.pack(">I5iI", 9994, 0, 0, 0, 0, 0, (100 + len(body)) // 2)
           + struct.pack("<ii8d", 1000, 21, 0, 0, 0, 0, 0, 0, 0, 0))
    (d / "w.shp").write_bytes(hdr + body)
    idx = b"".join(struct.pack(">ii", 50 + i * 18, 14) for i in range(4))
    xh = (struct.pack(">I5iI", 9994, 0, 0, 0, 0, 0, 50 + 4 * 4)
          + struct.pack("<ii8d", 1000, 21, 0, 0, 0, 0, 0, 0, 0, 0))
    (d / "w.shx").write_bytes(xh + idx)
    hl, rl, n = 65, 11, 4
    dbf = bytearray(b"\x03\x00\x00\x00" + struct.pack("<IHH", n, hl, rl) + b"\x00" * 20)
    dbf += b"F1".ljust(11, b"\x00") + b"C" + b"\x00" * 4 + bytes([10, 0]) + b"\x00" * 14 + b"\x0d"
    for i in range(n):
        dbf += b" " + f"v{i}".encode().ljust(10)
    (d / "w.dbf").write_bytes(bytes(dbf) + b"\x1a")
    out = tmp_path / "pmout"
    out.mkdir()
    result = repair_shapefile(
        str(d / "w.shp"), str(d / "w.shx"), str(d / "w.dbf"),
        str(out / "w.shp"), str(out / "w.shx"), str(out / "w.dbf"),
    )
    assert result.record_count == 4
    assert [i.record_number for i in result.issues] == [2]
    records = _read_records(str(out / "w.shp"))
    assert [r[2] for r in records] == [21, 0, 21, 21]
    assert records[0][1] == 14 and records[1][1] == 2


def test_constant_memory_on_large_layer(tmp_path):
    """3 万条记录的图层：修复过程峰值堆增长应远小于一条记录 × 记录数。"""
    import tracemalloc

    big = tmp_path / "big"
    big.mkdir()
    n = 30_000
    records = [
        struct.pack(">ii", i + 1, 10) + struct.pack("<idd", 1, 121.0 + i * 1e-5, 31.0 + i * 1e-5)
        for i in range(n)
    ]
    body = b"".join(records)
    header = bytearray((SAMPLES / "good" / "wells.shp").read_bytes()[:100])
    header[24:28] = struct.pack(">I", (100 + len(body)) // 2)
    (big / "wells.shp").write_bytes(bytes(header) + body)

    index = bytearray()
    offset = 50
    for i in range(n):
        index += struct.pack(">ii", offset, 10)
        offset += 14
    shx_header = bytearray((SAMPLES / "good" / "wells.shx").read_bytes()[:100])
    shx_header[24:28] = struct.pack(">I", 50 + n * 4)
    (big / "wells.shx").write_bytes(bytes(shx_header) + bytes(index))

    dbf = bytearray((SAMPLES / "good" / "wells.dbf").read_bytes())
    header_len = struct.unpack("<H", dbf[8:10])[0]
    record_len = struct.unpack("<H", dbf[10:12])[0]
    dbf[4:8] = struct.pack("<I", n)
    dbf = bytes(dbf[:header_len]) + (b" " + b"X" * (record_len - 1)) * n + b"\x1a"
    (big / "wells.dbf").write_bytes(dbf)

    out = tmp_path / "out2"
    out.mkdir()
    tracemalloc.start()
    result = repair_shapefile(
        str(big / "wells.shp"), str(big / "wells.shx"), str(big / "wells.dbf"),
        str(out / "wells.shp"), str(out / "wells.shx"), str(out / "wells.dbf"),
    )
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert result.record_count == n and result.issues == []
    # 30000 条 × 28 字节 ≈ 840 KiB；流式实现峰值应远低于该值（留出解释器余量，阈值 4 MiB）
    assert peak < 4 * 1024 * 1024, f"峰值内存 {peak} 字节，疑似随记录数增长"
    assert _read_records(str(out / "wells.shp"))[-1] == (n, 10, 1)


def test_http_full_flow_good_and_bad():
    client = TestClient(app)
    # 健康检查与首页
    assert client.get("/api/health").json() == {"ok": True}
    assert client.get("/").status_code == 200

    def upload(case: str):
        d = SAMPLES / case
        with open(d / "wells.shp", "rb") as a, open(d / "wells.shx", "rb") as b, open(d / "wells.dbf", "rb") as c:
            return client.post(
                "/api/repair",
                files={"shp": ("wells.shp", a, "application/octet-stream"),
                       "shx": ("wells.shx", b, "application/octet-stream"),
                       "dbf": ("wells.dbf", c, "application/octet-stream")},
            )

    resp = upload("middle_bad")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] and data["record_count"] == 6
    assert data["issues"][0]["record_number"] == 3
    assert data["verified"] is True

    dl = client.get(data["download_url"])
    assert dl.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(dl.content))
    assert sorted(zf.namelist()) == ["wells.dbf", "wells.shp", "wells.shx"]
    # ZIP 内三件套可独立重读
    shp_bytes = zf.read("wells.shp")
    assert struct.unpack(">I", shp_bytes[0:4])[0] == 9994

    bad = upload("bad_magic")
    assert bad.status_code == 422
    body = bad.json()
    assert body["rejected"] is True and "魔数" in body["reason"]
