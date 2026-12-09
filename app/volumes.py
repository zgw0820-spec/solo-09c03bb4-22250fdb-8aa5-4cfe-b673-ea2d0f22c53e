"""多存储卷管理：主卷/备用卷热切换、可写性探测、作业目录定位。

设计要点：
- 服务进程全程不重启，当前卷选择保存在内存（一把锁保护），切换即时生效；
- 切换前对目标卷做真实写探针（写 8 KiB 并 fsync），不可写时给出中文原因并保持当前卷；
- 每个修复作业在创建时落在当时的当前卷；作业查找跨全部卷进行，
  因此切换不影响已完成的作业，保留期内原下载链接始终有效。
"""

from __future__ import annotations

import errno
import os
import shutil
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

_PROBE_BYTES = 8 * 1024  # 写探针大小：足够发现只读/满卷，又不占可观空间


def human_io_reason(exc: OSError) -> str:
    """把 OSError 翻译成值班员能看懂的中文原因。"""
    if exc.errno == errno.ENOSPC:
        return "剩余空间不足（ENOSPC）"
    if exc.errno in (errno.EACCES, errno.EPERM):
        return "权限不足，无法写入"
    if exc.errno == errno.EROFS:
        return "文件系统为只读"
    if exc.errno == errno.ENOENT:
        return "路径不存在"
    if exc.errno == errno.ENOTDIR:
        return "路径组件不是目录"
    return f"I/O 错误：{exc.strerror or exc}"


@dataclass
class Volume:
    name: str   # 逻辑名：primary / standby
    root: Path
    label: str  # 展示名：主卷 / 备用卷

    def ensure_dir(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def probe_writable(self) -> tuple[bool, str]:
        """真实写探针：成功返回 (True, "")，失败返回 (False, 中文原因)。"""
        try:
            self.ensure_dir()
        except OSError as exc:
            return False, f"目录 {self.root} 不存在且无法创建（{human_io_reason(exc)}）"
        if not self.root.is_dir():
            return False, f"路径 {self.root} 已存在但不是目录"
        probe = self.root / f".write_probe_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        try:
            with probe.open("wb") as f:
                f.write(b"\x5a" * _PROBE_BYTES)
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            return False, human_io_reason(exc)
        finally:
            try:
                probe.unlink(missing_ok=True)
            except OSError:
                pass
        return True, ""

    def space(self) -> dict:
        """返回容量信息；目录不可用时报 error。"""
        try:
            usage = shutil.disk_usage(self.root)
        except OSError as exc:
            return {"ok": False, "error": human_io_reason(exc)}
        return {"ok": True, "total_bytes": usage.total, "free_bytes": usage.free}


class VolumeManager:
    """线程安全的卷注册表 + 当前卷指针。"""

    def __init__(self, volumes: list[Volume], active: str):
        if not volumes:
            raise ValueError("至少需要一个存储卷")
        names = [v.name for v in volumes]
        if len(set(names)) != len(names):
            raise ValueError(f"存储卷名称重复：{names}")
        if active not in names:
            raise ValueError(f"初始卷 {active!r} 不在已登记卷 {names} 中")
        self._volumes: dict[str, Volume] = {v.name: v for v in volumes}
        self._active = active
        self._lock = threading.Lock()

    def current(self) -> Volume:
        with self._lock:
            return self._volumes[self._active]

    def all(self) -> list[Volume]:
        return list(self._volumes.values())

    def get(self, name: str) -> Volume | None:
        return self._volumes.get(name)

    def switch(self, target: str) -> tuple[bool, str, Volume]:
        """切换到目标卷。返回 (是否成功, 失败原因, 切换后的当前卷)。

        目标卷写探针失败时保持原卷不变。
        """
        with self._lock:
            vol = self._volumes.get(target)
            if vol is None:
                return False, f"未知存储卷：{target}（可选：{sorted(self._volumes)}）", self._volumes[self._active]
            if target == self._active:
                return True, "", vol
            ok, reason = vol.probe_writable()
            if not ok:
                return False, f"目标卷「{vol.label}」不可写：{reason}。继续使用当前卷。", self._volumes[self._active]
            self._active = target
            return True, "", vol

    def fallback_candidates(self, exclude: str) -> list[Volume]:
        """ENOSPC 续办候选卷：排除出错卷，当前活动卷优先。"""
        current_name = self.current().name
        rest = [v for v in self._volumes.values() if v.name != exclude]
        rest.sort(key=lambda v: 0 if v.name == current_name else 1)
        return rest

    def find_job(self, job_id: str) -> Path | None:
        """跨全部卷查找作业目录（切换卷不影响已完成作业的下载）。"""
        for vol in self._volumes.values():
            path = vol.root / job_id
            if path.is_dir():
                return path
        return None

    def status(self) -> dict:
        """汇总各卷容量与可写性，供值班页展示。"""
        current_name = self.current().name
        items = []
        for vol in self._volumes.values():
            writable, reason = vol.probe_writable()
            info = {
                "name": vol.name,
                "label": vol.label,
                "root": str(vol.root),
                "active": vol.name == current_name,
                "writable": writable,
                "writable_reason": reason,
            }
            info.update(vol.space())
            items.append(info)
        return {"ok": True, "active": current_name, "volumes": items}


def build_from_env() -> VolumeManager:
    """从环境变量构建卷管理器。

    REPAIR_PRIMARY_DIR  主卷目录（缺省回退 REPAIR_JOB_DIR，再缺省 /tmp/well_repair_jobs）
    REPAIR_STANDBY_DIR  备用卷目录（缺省 /tmp/well_repair_jobs_standby）
    REPAIR_ACTIVE_VOLUME 初始当前卷（缺省 primary）
    """
    primary = (
        os.environ.get("REPAIR_PRIMARY_DIR")
        or os.environ.get("REPAIR_JOB_DIR")
        or "/tmp/well_repair_jobs"
    )
    standby = os.environ.get("REPAIR_STANDBY_DIR") or "/tmp/well_repair_jobs_standby"
    active = os.environ.get("REPAIR_ACTIVE_VOLUME", "primary")
    volumes = [
        Volume("primary", Path(primary), "主卷"),
        Volume("standby", Path(standby), "备用卷"),
    ]
    for vol in volumes:
        try:
            vol.ensure_dir()
        except OSError:
            pass  # 启动不致命：状态接口会报告，切换时还会再探测
    return VolumeManager(volumes, active=active if active in {v.name for v in volumes} else "primary")
