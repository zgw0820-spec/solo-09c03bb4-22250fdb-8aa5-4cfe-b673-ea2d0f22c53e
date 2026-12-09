"""生成指定条数的井点大三件套（用于复现"主卷写满"场景）。

用法：python3 scripts/make_big_sample.py <输出目录> <点数> [起始经度偏移]
输出 wells.shp / wells.shx / wells.dbf（点图层，结构与 samples/data/good 相同）。
"""

from __future__ import annotations

import os
import struct
import sys

SHP_MAGIC = 9994
SHAPE_POINT = 1


def _main_header(file_words: int, shape_type: int, bbox: tuple) -> bytes:
    xmin, ymin, xmax, ymax = bbox
    big = struct.pack(">I5iI", SHP_MAGIC, 0, 0, 0, 0, 0, file_words)
    little = struct.pack("<ii8d", 1000, shape_type, xmin, ymin, xmax, ymax, 0.0, 0.0, 0.0, 0.0)
    return big + little


def _dbf_field(name: str, ftype: str, length: int) -> bytes:
    desc = name.encode("ascii").ljust(11, b"\x00")
    desc += ftype.encode("ascii") + b"\x00" * 4 + bytes([length, 0]) + b"\x00" * 14
    assert len(desc) == 32
    return desc


def main() -> None:
    out_dir = sys.argv[1]
    n = int(sys.argv[2])
    os.makedirs(out_dir, exist_ok=True)

    # 井点沿龙泉路排布，坐标带足够扰动使 ZIP 压缩率接近真实数据
    xs, ys = [], []
    records = []
    for i in range(n):
        x = 121.4737 + (i % 500) * 0.000031 + (i // 500) * 0.000007
        y = 31.2304 + (i % 500) * 0.000017 - (i // 500) * 0.000011
        xs.append(x)
        ys.append(y)
        content = struct.pack("<idd", SHAPE_POINT, x, y)
        records.append(struct.pack(">ii", i + 1, len(content) // 2) + content)

    bbox = (min(xs), min(ys), max(xs), max(ys))
    body = b"".join(records)
    with open(os.path.join(out_dir, "wells.shp"), "wb") as f:
        f.write(_main_header((100 + len(body)) // 2, SHAPE_POINT, bbox))
        f.write(body)

    index = bytearray()
    offset = 50
    for rec in records:
        index += struct.pack(">ii", offset, 10)
        offset += len(rec) // 2
    with open(os.path.join(out_dir, "wells.shx"), "wb") as f:
        f.write(_main_header(50 + len(index) // 2, SHAPE_POINT, bbox))
        f.write(bytes(index))

    fields = [_dbf_field("WELL_ID", "C", 10), _dbf_field("ROAD", "C", 20), _dbf_field("STATUS", "C", 10)]
    header_len = 32 + 32 * len(fields) + 1
    record_len = 1 + 10 + 20 + 10
    header = bytearray([0x03, 126, 12, 8])
    header += struct.pack("<I", n)
    header += struct.pack("<HH", header_len, record_len)
    header += b"\x00" * 20
    for fd in fields:
        header += fd
    header += b"\x0D"
    with open(os.path.join(out_dir, "wells.dbf"), "wb") as f:
        f.write(bytes(header))
        for i in range(n):
            row = b" " + f"YS{i + 1:05d}".encode().ljust(10, b" ")
            row += f"龙泉路{i + 1}号井".encode("gbk", errors="replace").ljust(20, b" ")
            row += "在役".encode("gbk").ljust(10, b" ")
            f.write(row)
        f.write(b"\x1A")

    sizes = {ext: os.path.getsize(os.path.join(out_dir, f"wells.{ext}")) for ext in ("shp", "shx", "dbf")}
    print(f"{out_dir}: {n} 点, shp={sizes['shp']} shx={sizes['shx']} dbf={sizes['dbf']} 字节")


if __name__ == "__main__":
    main()
