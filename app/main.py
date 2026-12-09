"""雨水井点 Shapefile 修复服务（FastAPI）。

上传 Point Shapefile 三件套（.shp/.shx/.dbf），服务端流式逐条修复：
- 可修复的坏点以 Null Shape 占原位，属性行与删除标记原样保留；
- 文件级损坏返回中文原因并拒绝导出；
- 修复结果页列出不可恢复的原记录号与原因，提供三件套 ZIP 下载。

多卷存储：
- 主卷/备用卷热切换（值班页或 API），进程不重启，新作业落在所选卷；
- 作业在某卷修复/打包时若遇 ENOSPC，自动改到其余卷（当前活动卷优先）续办，
  原请求照常返回修复结果与完整 ZIP 下载链接，用户无需重传；
- 所有卷都写不成时作业报失败（507），半成品 ZIP 一律清除、不可下载；
- ZIP 先写临时名再原子改名发布，任何时刻都下载不到半包；
- 保留期内原链接下载同一份 ZIP；正在下载的作业不会被清理任务删除，
  且下载前先打开文件句柄，即使目录被清理也能完整传完。
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path

from fastapi import Body, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from .shapefile_repair import RepairError, RepairResult, repair_shapefile
from .volumes import Volume, VolumeManager, build_from_env, human_io_reason

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
VOLUMES: VolumeManager = build_from_env()
JOB_TTL_SECONDS = int(os.environ.get("REPAIR_JOB_TTL", "3600"))
MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 单文件 200 MiB 上限
ALLOWED_EXT = ("shp", "shx", "dbf")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
JOB_ID_RE = re.compile(r"[0-9a-f-]{36}")

app = FastAPI(title="雨水井点图层修复", version="1.1.0")


class ActiveDownloads:
    """正在下载的作业登记：清理任务跳过，保证保留期内的包完整传完。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def begin(self, job_id: str) -> None:
        with self._lock:
            self._counts[job_id] = self._counts.get(job_id, 0) + 1

    def end(self, job_id: str) -> None:
        with self._lock:
            left = self._counts.get(job_id, 0) - 1
            if left <= 0:
                self._counts.pop(job_id, None)
            else:
                self._counts[job_id] = left

    def active(self) -> set[str]:
        with self._lock:
            return set(self._counts)


DOWNLOADS = ActiveDownloads()


def _is_enospc(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and exc.errno == errno.ENOSPC


def _purge_old_jobs() -> None:
    """清理全部卷上的过期作业目录；正在下载的作业跳过。"""
    skip = DOWNLOADS.active()
    now = time.time()
    for vol in VOLUMES.all():
        root = vol.root
        if not root.is_dir():
            continue
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if (
                    child.is_dir()
                    and JOB_ID_RE.fullmatch(child.name)
                    and child.name not in skip
                    and now - child.stat().st_mtime > JOB_TTL_SECONDS
                ):
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                continue


def _remove_job_dir(path: Path) -> None:
    """整体删除作业目录（含半成品 ZIP），保证半包不可下载。"""
    shutil.rmtree(path, ignore_errors=True)


def _job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=404, detail="作业不存在")
    path = VOLUMES.find_job(job_id)
    if path is None:
        raise HTTPException(status_code=404, detail="作业不存在或已过期")
    return path


def _pack_zip(out_paths: dict[str, Path], zip_path: Path) -> Path:
    """把三件套打成 ZIP。先写临时文件再原子改名：任何时刻半包都不可见。"""
    tmp_path = zip_path.parent / (zip_path.name + ".part")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for ext in ALLOWED_EXT:
                zf.write(out_paths[ext], arcname=out_paths[ext].name)
        os.replace(tmp_path, zip_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return zip_path


def _repair_and_pack(in_paths: dict[str, Path], out_paths: dict[str, Path], zip_path: Path) -> RepairResult:
    """在指定卷上执行修复并打包。RepairError / OSError(ENOSPC) 向上抛。"""
    result = repair_shapefile(
        str(in_paths["shp"]), str(in_paths["shx"]), str(in_paths["dbf"]),
        str(out_paths["shp"]), str(out_paths["shx"]), str(out_paths["dbf"]),
    )
    _pack_zip(out_paths, zip_path)
    return result


def _success_payload(
    job_id: str,
    base: str,
    result: RepairResult,
    zip_path: Path,
    volume: Volume,
    fallback: dict | None,
) -> dict:
    payload = {
        "ok": True,
        "job_id": job_id,
        "base": base,
        "record_count": result.record_count,
        "repaired_count": len(result.issues),
        "issues": [{"record_number": it.record_number, "reason": it.reason} for it in result.issues],
        "files": {
            "shp_bytes": result.shp_size,
            "shx_bytes": result.shx_size,
            "dbf_bytes": result.dbf_size,
            "zip_bytes": zip_path.stat().st_size,
        },
        "verified": result.verified,
        "volume": volume.name,
        "volume_label": volume.label,
        "fallback": fallback,
        "download_url": f"/api/jobs/{job_id}/download?base={base}",
    }
    return payload


def _finish_on_other_volume(
    job_id: str,
    base: str,
    in_paths: dict[str, Path],
    failed_vol: Volume,
    first_exc: OSError,
) -> JSONResponse:
    """ENOSPC 续办：换到其余卷（当前活动卷优先）重做修复+打包。

    输入文件仍可从源卷读取；成功后删除源卷残留，作业完整落在续办卷。
    所有卷都失败时清除全部半成品并返回 507，半包不可下载。
    """
    errors = [f"{failed_vol.label}（{failed_vol.root}）：{human_io_reason(first_exc)}"]
    for vol in VOLUMES.fallback_candidates(exclude=failed_vol.name):
        work = vol.root / job_id
        out_paths = {ext: work / "out" / f"{base}.{ext}" for ext in ALLOWED_EXT}
        zip_path = work / "out" / f"{base}_repaired.zip"
        try:
            (work / "out").mkdir(parents=True, exist_ok=True)
            result = _repair_and_pack(in_paths, out_paths, zip_path)
        except RepairError:
            # 输入未变，修复结果应是确定性的；走到这里属于内部错误
            _remove_job_dir(work)
            _remove_job_dir(failed_vol.root / job_id)
            raise HTTPException(status_code=500, detail="换卷续办时修复结果不一致，请联系运维")
        except OSError as exc:
            _remove_job_dir(work)
            errors.append(f"{vol.label}（{vol.root}）：{human_io_reason(exc)}")
            continue
        # 续办成功：源卷残留（输入 + 半成品）整体清除，作业只留在续办卷
        _remove_job_dir(failed_vol.root / job_id)
        payload = _success_payload(
            job_id, base, result, zip_path, vol,
            fallback={
                "from": failed_vol.name,
                "from_label": failed_vol.label,
                "to": vol.name,
                "to_label": vol.label,
                "reason": human_io_reason(first_exc),
            },
        )
        return JSONResponse(payload)

    # 所有卷都写不成：清除源卷半成品，作业失败，半包不可下载
    _remove_job_dir(failed_vol.root / job_id)
    return JSONResponse(
        status_code=507,
        content={
            "ok": False,
            "rejected": False,
            "reason": "所有存储卷均写入失败，作业已放弃，半成品已清除。请腾出空间或联系值班员后重新上传。",
            "volume_errors": errors,
        },
    )


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/api/volumes")
def volumes_status() -> dict:
    return VOLUMES.status()


@app.post("/api/volumes/switch")
def switch_volume(payload: dict = Body(...)) -> JSONResponse:
    target = str(payload.get("target", ""))
    ok, reason, current = VOLUMES.switch(target)
    status = VOLUMES.status()
    if not ok:
        return JSONResponse(status_code=422, content={**status, "ok": False, "reason": reason})
    return JSONResponse({**status, "ok": True, "reason": ""})


@app.post("/api/repair")
async def repair(
    shp: UploadFile = File(..., description="几何文件 .shp"),
    shx: UploadFile = File(..., description="索引文件 .shx"),
    dbf: UploadFile = File(..., description="属性表 .dbf"),
) -> JSONResponse:
    _purge_old_jobs()
    uploads = {"shp": shp, "shx": shx, "dbf": dbf}
    for ext, up in uploads.items():
        if not (up.filename or "").lower().endswith(f".{ext}"):
            raise HTTPException(status_code=400, detail=f"请上传 .{ext} 文件（收到：{up.filename}）")

    raw_base = SAFE_NAME.sub("_", Path(shp.filename or "wells").stem) or "wells"
    base = raw_base[:64]
    job_id = str(uuid.uuid4())
    start_vol = VOLUMES.current()
    work = start_vol.root / job_id

    in_paths: dict[str, Path] = {}
    try:
        (work / "in").mkdir(parents=True, exist_ok=True)
        for ext, up in uploads.items():
            dest = work / "in" / f"{base}.{ext}"
            in_paths[ext] = dest
            # 分块落盘，避免整文件读入内存
            size = 0
            with dest.open("wb") as f:
                while True:
                    chunk = await up.read(64 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail=f".{ext} 文件超过 200 MiB 上限")
                    f.write(chunk)
            if size == 0:
                raise HTTPException(status_code=400, detail=f".{ext} 上传内容为空")
    except HTTPException:
        _remove_job_dir(work)
        raise
    except OSError as exc:
        # 上传流不可重放，无法替用户续传；清理已落盘部分并说明原因
        _remove_job_dir(work)
        if _is_enospc(exc):
            return JSONResponse(
                status_code=507,
                content={
                    "ok": False,
                    "rejected": False,
                    "reason": (
                        f"当前卷「{start_vol.label}」空间不足（ENOSPC），上传未接收完整。"
                        "请在值班页切换到备用卷后重新上传。"
                    ),
                },
            )
        raise HTTPException(status_code=500, detail=f"写入上传文件失败：{human_io_reason(exc)}")

    out_paths = {ext: work / "out" / f"{base}.{ext}" for ext in ALLOWED_EXT}
    zip_path = work / "out" / f"{base}_repaired.zip"
    try:
        (work / "out").mkdir(parents=True, exist_ok=True)
        result = _repair_and_pack(in_paths, out_paths, zip_path)
    except RepairError as exc:
        _remove_job_dir(work)
        return JSONResponse(status_code=422, content={"ok": False, "rejected": True, "reason": str(exc)})
    except OSError as exc:
        if not _is_enospc(exc):
            _remove_job_dir(work)
            raise HTTPException(status_code=500, detail=f"写出修复结果失败：{human_io_reason(exc)}")
        # 主卷写满：换卷续办，原请求照常返回完整 ZIP 链接，用户无需重传
        return _finish_on_other_volume(job_id, base, in_paths, start_vol, exc)

    return JSONResponse(_success_payload(job_id, base, result, zip_path, start_vol, fallback=None))


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str) -> JSONResponse:
    work = _job_dir(job_id)
    zips = list((work / "out").glob("*_repaired.zip"))
    if not zips:
        raise HTTPException(status_code=404, detail="修复结果不存在")
    return JSONResponse({"ok": True, "zip": zips[0].name})


@app.get("/api/jobs/{job_id}/download")
def download(job_id: str, base: str) -> StreamingResponse:
    work = _job_dir(job_id)
    safe_base = SAFE_NAME.sub("_", base)[:64]
    zip_path = work / "out" / f"{safe_base}_repaired.zip"
    if not zip_path.is_file():
        raise HTTPException(status_code=404, detail="ZIP 不存在或已被清理")

    # 登记活跃下载（清理任务会跳过本作业），并先打开句柄：
    # 即使保留期一到目录被清理，已打开的句柄仍能把同一份 ZIP 完整传完。
    DOWNLOADS.begin(job_id)
    try:
        f = zip_path.open("rb")
    except OSError:
        DOWNLOADS.end(job_id)
        raise HTTPException(status_code=404, detail="ZIP 不存在或已被清理")

    def iter_chunks():
        try:
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            f.close()
            DOWNLOADS.end(job_id)

    return StreamingResponse(
        iter_chunks(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_base}_repaired.zip"'},
    )


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}
