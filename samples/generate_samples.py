"""生成修复页所需的四组样例 Point Shapefile（纯标准库实现）。

样例目录（samples/）：
  good/            完好点图层，6 个雨水井点，含一条已删除标记的属性行
  middle_bad/      第 3 点几何损坏（形状类型被改写、长度不符），其余好点
  tail_truncated/  最后 2 条几何记录被截断，索引与属性表完好
  bad_magic/       .shp 与 .shx 文件头魔数被破坏（应拒绝导出）

另生成两个仅供测试的拒绝场景（tests 用）：
  bad_overlap/     索引条目重叠/倒序
  dbf_truncated/   属性表截断
"""

from __future__ import annotations

import os
import shutil
import struct

SHP_MAGIC = 9994
SHAPE_POINT = 1
SHAPE_NULL = 0

# 样例井点：记录号沿用养护补测表编号（WELL_ID 字段保留原编号）
WELLS = [
    ("YS001", 121.4737, 31.2304),
    ("YS002", 121.4751, 31.2318),
    ("YS003", 121.4766, 31.2297),
    ("YS004", 121.4782, 31.2309),
    ("YS005", 121.4795, 31.2286),
    ("YS006", 121.4809, 31.2322),
]


def _main_header(file_words: int, shape_type: int, bbox: tuple) -> bytes:
    xmin, ymin, xmax, ymax = bbox
    big = struct.pack(">I5iI", SHP_MAGIC, 0, 0, 0, 0, 0, file_words)  # 28 字节
    little = struct.pack("<ii8d", 1000, shape_type,
                         xmin, ymin, xmax, ymax, 0.0, 0.0, 0.0, 0.0)   # 72 字节
    return big + little


def _point_record(record_number: int, x: float, y: float) -> bytes:
    content = struct.pack("<idd", SHAPE_POINT, x, y)  # 4 + 8 + 8 = 20 字节
    return struct.pack(">ii", record_number, len(content) // 2) + content


def _null_record(record_number: int) -> bytes:
    return struct.pack(">ii", record_number, 2) + struct.pack("<i", SHAPE_NULL)


def _dbf_field(name: str, ftype: str = "C", length: int = 16) -> bytes:
    desc = name.encode("ascii").ljust(11, b"\x00")
    desc += ftype.encode("ascii")
    desc += b"\x00" * 4          # 数据地址（内存态，磁盘为 0）
    desc += bytes([length, 0])   # 长度、小数位
    desc += b"\x00" * 14
    assert len(desc) == 32
    return desc


def _build_dbf(path: str, rows: list[tuple[str, str, str]], deleted: set[int]) -> None:
    """rows: (WELL_ID, ROAD, STATUS)；deleted 为 0 基行号集合，对应行打删除标记。"""
    fields = [
        _dbf_field("WELL_ID", "C", 10),
        _dbf_field("ROAD", "C", 20),
        _dbf_field("STATUS", "C", 10),
    ]
    header_len = 32 + 32 * len(fields) + 1
    record_len = 1 + 10 + 20 + 10
    n = len(rows)
    header = bytearray()
    header += bytes([0x03])
    header += bytes([126, 12, 8])  # 最后更新 YY/MM/DD（2026-12-08）
    header += struct.pack("<I", n)
    header += struct.pack("<HH", header_len, record_len)
    header += b"\x00" * 20
    for fdesc in fields:
        header += fdesc
    header += b"\x0D"
    assert len(header) == header_len

    body = bytearray()
    for i, row in enumerate(rows):
        mark = b"*" if i in deleted else b" "
        body += mark
        for value, width in zip(row, (10, 20, 10)):
            body += value.encode("gbk", errors="replace").ljust(width, b" ")
    with open(path, "wb") as f:
        f.write(header)
        f.write(body)
        f.write(b"\x1A")


def _build_good(base_dir: str) -> None:
    """写一套完好的三件套。"""
    records = [_point_record(i + 1, x, y) for i, (_, x, y) in enumerate(WELLS)]
    total_words = 50 + sum(len(r) // 2 for r in records)
    xs = [w[1] for w in WELLS]
    ys = [w[2] for w in WELLS]
    bbox = (min(xs), min(ys), max(xs), max(ys))
    shp = _main_header(total_words, SHAPE_POINT, bbox) + b"".join(records)

    index = bytearray()
    offset = 50
    for i, r in enumerate(records):
        content_words = len(r) // 2 - 4  # 去掉记录头 8 字节
        index += struct.pack(">ii", offset, content_words)
        offset += len(r) // 2
    shx = _main_header(50 + len(index) // 2, SHAPE_POINT, bbox) + bytes(index)

    rows = [(wid, f"龙泉路{i + 1}号井", "在役") for i, (wid, _, _) in enumerate(WELLS)]
    with open(os.path.join(base_dir, "wells.shp"), "wb") as f:
        f.write(shp)
    with open(os.path.join(base_dir, "wells.shx"), "wb") as f:
        f.write(shx)
    _build_dbf(os.path.join(base_dir, "wells.dbf"), rows, deleted={3})


def _copy_good_triplet(src_dir: str, dst_dir: str) -> None:
    for ext in ("shp", "shx", "dbf"):
        shutil.copyfile(
            os.path.join(src_dir, f"wells.{ext}"),
            os.path.join(dst_dir, f"wells.{ext}"),
        )


def _build_middle_bad(good_dir: str, dst_dir: str) -> None:
    """第 3 条记录：形状类型改成非法值 99，并把记录头长度改坏。"""
    _copy_good_triplet(good_dir, dst_dir)
    shp_path = os.path.join(dst_dir, "wells.shp")
    with open(shp_path, "r+b") as f:
        # 前两条各 28 字节，第三条从 100 + 2*28 = 156 开始
        f.seek(156)
        f.write(struct.pack(">ii", 3, 99))          # 记录号对，长度被改成 99 字
        f.write(struct.pack("<i", 99))              # 内容形状类型非法


def _build_tail_truncated(good_dir: str, dst_dir: str) -> None:
    """砍掉 .shp 最后两条记录的物理字节（.shx/.dbf 保持完好）。"""
    _copy_good_triplet(good_dir, dst_dir)
    shp_path = os.path.join(dst_dir, "wells.shp")
    size = os.path.getsize(shp_path)
    # 每条点记录 28 字节，整记录截掉最后 2 条（56 字节），尾部不留半条
    with open(shp_path, "r+b") as f:
        f.truncate(size - 56)


def _build_bad_magic(good_dir: str, dst_dir: str) -> None:
    _copy_good_triplet(good_dir, dst_dir)
    for ext in ("shp", "shx"):
        p = os.path.join(dst_dir, f"wells.{ext}")
        with open(p, "r+b") as f:
            f.seek(0)
            f.write(struct.pack(">I", 0xDEADBEEF))


def _build_bad_overlap(good_dir: str, dst_dir: str) -> None:
    """索引第 4 条偏移回退，制造重叠/倒序。"""
    _copy_good_triplet(good_dir, dst_dir)
    shx_path = os.path.join(dst_dir, "wells.shx")
    with open(shx_path, "r+b") as f:
        # 第 4 条索引条目：头 100 字节 + 3*8
        f.seek(100 + 3 * 8)
        f.write(struct.pack(">ii", 50 + 28, 10))  # 偏移回退到第二条记录处


def _build_dbf_truncated(good_dir: str, dst_dir: str) -> None:
    _copy_good_triplet(good_dir, dst_dir)
    p = os.path.join(dst_dir, "wells.dbf")
    with open(p, "r+b") as f:
        f.truncate(os.path.getsize(p) - 40)


def generate_all(root: str) -> dict[str, str]:
    if os.path.isdir(root):
        shutil.rmtree(root)
    dirs = {
        "good": "完好样例（6 点，第 4 行属性带删除标记）",
        "middle_bad": "中间坏点样例（第 3 点类型与长度损坏）",
        "tail_truncated": "尾部截断样例（最后 2 点几何丢失）",
        "bad_magic": "魔数错误样例（.shp/.shx 头魔数被破坏）",
        "bad_overlap": "索引重叠样例（第 4 条索引倒序，仅供测试）",
        "dbf_truncated": "属性表截断样例（仅供测试）",
    }
    for name in dirs:
        os.makedirs(os.path.join(root, name), exist_ok=True)
    good_dir = os.path.join(root, "good")
    _build_good(good_dir)
    _build_middle_bad(good_dir, os.path.join(root, "middle_bad"))
    _build_tail_truncated(good_dir, os.path.join(root, "tail_truncated"))
    _build_bad_magic(good_dir, os.path.join(root, "bad_magic"))
    _build_bad_overlap(good_dir, os.path.join(root, "bad_overlap"))
    _build_dbf_truncated(good_dir, os.path.join(root, "dbf_truncated"))
    return dirs


if __name__ == "__main__":
    import sys

    default = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    target = sys.argv[1] if len(sys.argv) > 1 else default
    info = generate_all(target)
    for name, desc in info.items():
        d = os.path.join(target, name)
        files = sorted(os.listdir(d))
        print(f"{name:14s} {desc}  -> {files}")
