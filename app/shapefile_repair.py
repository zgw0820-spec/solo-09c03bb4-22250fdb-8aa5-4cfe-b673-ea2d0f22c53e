"""流式 Point Shapefile 修复核心。

所有文件均分块读取/写出，内存占用与记录数无关（O(1) 条记录级数据）。
仅处理点族图层（Point / PointM / PointZ）。

修复规则：
- 可恢复的坏记录（类型/长度/记录号不符、内容截断）用 Null Shape 占住原记录槽，
  后续好点原样保留；.dbf 的属性行与删除标记完全不动。
- 文件级损坏（魔数错、索引/属性表截断、索引条目重叠或倒序、索引与属性行数不符等）
  抛出 RepairError，拒绝导出。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import BinaryIO

SHP_MAGIC = 9994
SHP_VERSION = 1000
SHAPE_NULL = 0
POINT_SHAPES = {1: 10, 21: 14, 11: 26}  # 形状类型 -> 内容长度（16 位字）：Point/PointM/PointZ
DBF_TERMINATOR = 0x0D
DBF_EOF = 0x1A
HEADER_WORDS = 50
_CHUNK = 1 << 16  # 64 KiB 分块


class RepairError(Exception):
    """文件级损坏，无法导出。"""


@dataclass
class RecordIssue:
    record_number: int  # 原记录号（1 起）
    reason: str


@dataclass
class RepairResult:
    record_count: int
    issues: list[RecordIssue] = field(default_factory=list)
    shp_size: int = 0
    shx_size: int = 0
    dbf_size: int = 0
    verified: bool = False


def _read_exact(f: BinaryIO, n: int, what: str) -> bytes:
    data = f.read(n)
    if len(data) != n:
        raise RepairError(f"{what}截断：需要 {n} 字节，实际仅 {len(data)} 字节")
    return data


def _parse_main_header(buf: bytes, what: str) -> tuple[int, int, int, int]:
    """解析 100 字节主文件头（.shp/.shx 共用）。返回 (魔数, 版本, 形状类型, 头内文件长度字)。"""
    if len(buf) != 100:
        raise RepairError(f"{what}头截断：需要 100 字节，实际 {len(buf)} 字节")
    magic = int.from_bytes(buf[0:4], "big")
    if magic != SHP_MAGIC:
        raise RepairError(
            f"{what}魔数错误：应为 {SHP_MAGIC}（0x{SHP_MAGIC:08X}），实际为 {magic}（0x{magic:08X}）"
        )
    version = int.from_bytes(buf[28:32], "little")
    if version != SHP_VERSION:
        raise RepairError(f"{what}版本号错误：应为 {SHP_VERSION}，实际为 {version}")
    shape_type = int.from_bytes(buf[32:36], "little")
    file_words = int.from_bytes(buf[24:28], "big")
    return magic, version, shape_type, file_words


def _read_dbf_header(path: str) -> tuple[int, int, int]:
    """只读 .dbf 文件头（不读表体），返回 (记录数, 头长度, 单条记录长度)。"""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        prefix = _read_exact(f, 32, "属性表（.dbf）头")
        version = prefix[0]
        # 常见 dBASE III/IV/VFP 版本标志：0x03/0x83/0x8B/0x8E/0xF5/0xFB 等，低 3 位为 3
        if (version & 0x07) != 3 and version not in (0x04, 0x30, 0x31):
            raise RepairError(f"属性表（.dbf）版本标志无法识别：0x{version:02X}")
        n_records = int.from_bytes(prefix[4:8], "little")
        header_len = int.from_bytes(prefix[8:10], "little")
        record_len = int.from_bytes(prefix[10:12], "little")
        if header_len < 33:
            raise RepairError(f"属性表（.dbf）头长度字段非法：{header_len}")
        if record_len <= 1:
            raise RepairError(f"属性表（.dbf）记录长度字段非法：{record_len}")
        if size < header_len:
            raise RepairError(
                f"属性表（.dbf）头截断：声明头长度 {header_len} 字节，物理文件仅 {size} 字节"
            )
        rest = f.read(header_len - 32)
        if len(rest) != header_len - 32:
            raise RepairError("属性表（.dbf）字段描述区截断")
        header = prefix + rest
        # 字段描述区以 0x0D 结束
        if header[header_len - 1] != DBF_TERMINATOR:
            raise RepairError(
                f"属性表（.dbf）字段描述区缺少结束标记 0x0D（头长度声明 {header_len} 字节）"
            )
    return n_records, header_len, record_len


def _validate_index(shx_path: str) -> int:
    """一遍流式校验 .shx 索引，返回记录数。

    校验：魔数/版本、文件长度、条目偏移递增不重叠、长度合法、不越过 .shp 物理结尾。
    只保留上一条条目，O(1) 内存。
    """
    size = os.path.getsize(shx_path)
    if size < 100:
        raise RepairError(f"索引（.shx）截断：仅 {size} 字节，不足 100 字节文件头")
    with open(shx_path, "rb") as f:
        header = _read_exact(f, 100, "索引（.shx）")
        _, _, shape_type, file_words = _parse_main_header(header, "索引（.shx）")
        if shape_type not in POINT_SHAPES:
            raise RepairError(
                f"索引（.shx）声明的形状类型 {shape_type} 不是受支持的点图层（{sorted(POINT_SHAPES)}）"
            )
        if file_words * 2 != size:
            raise RepairError(
                f"索引（.shx）长度不一致：头声明 {file_words * 2} 字节，物理文件 {size} 字节（索引截断或损坏）"
            )
        body = size - 100
        if body % 8 != 0:
            raise RepairError(f"索引（.shx）记录体长度 {body} 不是 8 字节的整数倍（索引截断）")
        count = body // 8
        prev_offset = HEADER_WORDS - 1  # 首条偏移必须 >= 50 字
        index = 0
        while True:
            entry = f.read(8)
            if not entry:
                break
            if len(entry) != 8:
                raise RepairError("索引（.shx）条目截断：剩余字节不足 8 字节")
            offset_words, length_words = int.from_bytes(entry[0:4], "big"), int.from_bytes(entry[4:8], "big")
            index += 1
            if offset_words < HEADER_WORDS:
                raise RepairError(
                    f"索引第 {index} 条偏移 {offset_words} 字落入文件头（应 >= {HEADER_WORDS}）"
                )
            if offset_words <= prev_offset:
                raise RepairError(
                    f"索引条目倒序/重叠：第 {index} 条偏移 {offset_words} 字未大于上一条 {prev_offset} 字"
                )
            if length_words < 2:
                raise RepairError(
                    f"索引第 {index} 条内容长度 {length_words} 字非法（记录头本身至少 2 字）"
                )
            prev_offset = offset_words
        return count


def _validate_dbf(path: str, expected_records: int) -> tuple[int, int]:
    """校验 .dbf 头与表体边界（不读取表体内容），返回 (头长度, 单条记录长度)。"""
    size = os.path.getsize(path)
    n_records, header_len, record_len = _read_dbf_header(path)
    if n_records != expected_records:
        raise RepairError(
            f"索引与属性行数不符：.shx 有 {expected_records} 条记录，.dbf 头声明 {n_records} 条"
        )
    expected_body = n_records * record_len
    body_end = header_len + expected_body
    # 表体后允许带 0x1A EOF（可有 1 字节，也可能缺失）
    if size < body_end:
        raise RepairError(
            f"属性表（.dbf）截断：头声明需 {body_end} 字节，物理文件仅 {size} 字节"
        )
    tail = size - body_end
    if tail > 1:
        # dBASE 表体后仅允许单个 EOF 标记
        raise RepairError(f"属性表（.dbf）表体后存在 {tail} 字节多余数据，结构无法确认")
    if tail == 1:
        with open(path, "rb") as f:
            f.seek(body_end)
            if f.read(1)[0] != DBF_EOF:
                raise RepairError("属性表（.dbf）表体结束标记不是 0x1A，结构无法确认")
    return header_len, record_len


def _stream_copy(src: BinaryIO, dst: BinaryIO, n: int) -> None:
    remain = n
    while remain:
        chunk = src.read(min(_CHUNK, remain))
        if not chunk:
            raise RepairError(f"读取源文件时意外到达结尾（还差 {remain} 字节）")
        dst.write(chunk)
        remain -= len(chunk)


def _drain(src: BinaryIO, n: int) -> None:
    remain = n
    while remain > 0:
        chunk = src.read(min(_CHUNK, remain))
        if not chunk:
            return
        remain -= len(chunk)


def _null_record(record_number: int) -> bytes:
    head = record_number.to_bytes(4, "big") + (2).to_bytes(4, "big")
    return head + (SHAPE_NULL).to_bytes(4, "little")


def _patch_file_length(path: str, size_bytes: int) -> None:
    if size_bytes % 2 != 0:
        raise RepairError(f"输出文件 {path} 长度为奇数，无法以 16 位字表示")
    with open(path, "r+b") as f:
        f.seek(24)
        f.write((size_bytes // 2).to_bytes(4, "big"))


def _verify_repair(shp_path: str, shx_path: str, dbf_path: str,
                   expected_count: int, header_len: int, record_len: int) -> None:
    """重读成品，逐条核对新索引偏移/长度与重建后几何文件完全吻合。"""
    shp_size = os.path.getsize(shp_path)
    shx_size = os.path.getsize(shx_path)
    dbf_size = os.path.getsize(dbf_path)
    if shx_size != 100 + expected_count * 8:
        raise RepairError("自检失败：新索引长度与记录数不符")
    expected_dbf = header_len + expected_count * record_len
    if dbf_size not in (expected_dbf, expected_dbf + 1):
        raise RepairError("自检失败：属性表输出长度异常")
    with open(shx_path, "rb") as ix, open(shp_path, "rb") as gf:
        ix.seek(100)
        cursor = 100
        n = 0
        while True:
            entry = ix.read(8)
            if not entry:
                break
            if len(entry) != 8:
                raise RepairError("自检失败：新索引条目截断")
            off_words, len_words = int.from_bytes(entry[0:4], "big"), int.from_bytes(entry[4:8], "big")
            if off_words * 2 != cursor:
                raise RepairError(
                    f"自检失败：第 {n + 1} 条索引偏移 {off_words * 2} 与几何文件实际位置 {cursor} 不符"
                )
            gf.seek(cursor)
            rec_head = gf.read(8)
            if len(rec_head) != 8:
                raise RepairError("自检失败：几何文件记录头截断")
            content_len_words = int.from_bytes(rec_head[4:8], "big")
            if content_len_words != len_words:
                raise RepairError(
                    f"自检失败：第 {n + 1} 条索引长度 {len_words} 字与记录头 {content_len_words} 字不符"
                )
            if gf.tell() + content_len_words * 2 > shp_size:
                raise RepairError("自检失败：几何记录越过文件结尾")
            cursor += 8 + content_len_words * 2
            n += 1
        if n != expected_count:
            raise RepairError(f"自检失败：索引条目 {n} 条，应为 {expected_count} 条")
        if cursor != shp_size:
            raise RepairError(f"自检失败：几何文件 {shp_size} 字节存在 {shp_size - cursor} 字节悬空尾部")


def repair_shapefile(shp_path: str, shx_path: str, dbf_path: str,
                     out_shp: str, out_shx: str, out_dbf: str) -> RepairResult:
    """执行流式修复并写出三件套，返回逐记录问题清单与自检结果。"""
    # 1. 校验索引（魔数、版本、长度、条目顺序/重叠/越界）
    record_count = _validate_index(shx_path)
    # 2. 校验属性表并核对行数
    header_len, record_len = _validate_dbf(dbf_path, record_count)
    # 3. 校验几何文件头
    shp_disk_size = os.path.getsize(shp_path)
    if shp_disk_size < 100:
        raise RepairError(f"几何文件（.shp）截断：仅 {shp_disk_size} 字节，不足 100 字节文件头")
    with open(shp_path, "rb") as shp_in:
        shp_header = _read_exact(shp_in, 100, "几何文件（.shp）")
        _, _, shp_type, _ = _parse_main_header(shp_header, "几何文件（.shp）")
        if shp_type not in POINT_SHAPES:
            raise RepairError(
                f"几何文件（.shp）形状类型 {shp_type} 不是受支持的点图层（{sorted(POINT_SHAPES)}）"
            )
        with open(shx_path, "rb") as _shx_head:
            _, _, shx_type, _ = _parse_main_header(
                _read_exact(_shx_head, 100, "索引（.shx）"), "索引（.shx）"
            )
        if shx_type != shp_type:
            raise RepairError(
                f".shp 与 .shx 形状类型不一致：几何文件为 {shp_type}，索引为 {shx_type}"
            )
        # 物理长度与头声明不一致通常意味着尾部截断；按索引逐条修复即可处理，不在此拒绝

        with open(shx_path, "rb") as shx_in, open(out_shp, "wb") as shp_out, open(out_shx, "wb") as shx_out:
            # 输出头：原头复制，文件长度稍后回填
            shp_out.write(shp_header)
            shx_header = shx_in.read(100)  # 索引头原样（魔数/版本/类型一致已校验）
            shx_out.write(shx_header)

            issues: list[RecordIssue] = []
            out_offset_bytes = 100

            for i in range(record_count):
                entry = shx_in.read(8)
                if len(entry) != 8:
                    raise RepairError("索引（.shx）条目在修复过程中截断")
                off_words = int.from_bytes(entry[0:4], "big")
                len_words = int.from_bytes(entry[4:8], "big")
                rec_start = off_words * 2
                content_bytes = len_words * 2
                null_used = False
                reason = ""

                # 整条记录（含 8 字节记录头）是否落在物理文件内
                if rec_start + 8 + content_bytes > shp_disk_size:
                    null_used = True
                    if rec_start >= shp_disk_size:
                        reason = "几何记录截断：记录起点已超出 .shp 物理结尾"
                    elif shp_disk_size - rec_start < 8:
                        reason = "几何记录截断：记录头不完整"
                    else:
                        reason = (
                            f"几何记录截断：索引要求 {8 + content_bytes} 字节，"
                            f"该位置仅剩 {shp_disk_size - rec_start} 字节"
                        )
                else:
                    shp_in.seek(rec_start)
                    rec_head = shp_in.read(8)
                    rec_no = int.from_bytes(rec_head[0:4], "big")
                    head_len_words = int.from_bytes(rec_head[4:8], "big")
                    if head_len_words != len_words:
                        null_used = True
                        reason = (
                            f"记录长度不符：记录头声明 {head_len_words} 字，"
                            f"索引登记 {len_words} 字"
                        )
                    elif rec_no != i + 1:
                        null_used = True
                        reason = f"记录号不符：实际为 {rec_no}，按顺序应为 {i + 1}"
                    else:
                        shape_type = int.from_bytes(shp_in.read(4), "little")
                        shp_in.seek(rec_start + 8)  # 回到内容起点
                        if shape_type == SHAPE_NULL:
                            if len_words != 2:
                                null_used = True
                                reason = f"Null Shape 长度异常：内容长度应为 2 字，实际 {len_words} 字"
                        elif shape_type not in POINT_SHAPES:
                            null_used = True
                            reason = f"形状类型 {shape_type} 非法（点图层仅允许 {sorted(POINT_SHAPES)} 或 0）"
                        elif POINT_SHAPES[shape_type] != len_words:
                            null_used = True
                            reason = (
                                f"形状类型 {shape_type} 长度不符：应为 {POINT_SHAPES[shape_type]} 字，"
                                f"实际 {len_words} 字"
                            )

                if null_used:
                    # 丢弃坏记录在源文件中可能占用的字节（若起点尚在文件内），保持流位置干净
                    if rec_start < shp_disk_size:
                        shp_in.seek(rec_start)
                        _drain(shp_in, min(8 + content_bytes, shp_disk_size - rec_start))
                    shp_out.write(_null_record(i + 1))
                    out_len_words = 2
                    issues.append(RecordIssue(i + 1, reason))
                else:
                    shp_in.seek(rec_start)
                    _stream_copy(shp_in, shp_out, 8 + content_bytes)
                    out_len_words = len_words

                shx_out.write(
                    (out_offset_bytes // 2).to_bytes(4, "big")
                    + out_len_words.to_bytes(4, "big")
                )
                out_offset_bytes += 8 + out_len_words * 2

    # 4. 属性表原样复制（删除标记、字段值、行序全部保留），分块进行
    with open(dbf_path, "rb") as src, open(out_dbf, "wb") as dst:
        _stream_copy(src, dst, os.path.getsize(dbf_path))

    shp_size = os.path.getsize(out_shp)
    shx_size = os.path.getsize(out_shx)
    dbf_size = os.path.getsize(out_dbf)
    _patch_file_length(out_shp, shp_size)
    _patch_file_length(out_shx, shx_size)

    # 5. 成品重读自检：新索引偏移/长度必须与重建后的几何文件逐条吻合
    _verify_repair(out_shp, out_shx, out_dbf, record_count, header_len, record_len)

    return RepairResult(
        record_count=record_count,
        issues=issues,
        shp_size=shp_size,
        shx_size=shx_size,
        dbf_size=dbf_size,
        verified=True,
    )
