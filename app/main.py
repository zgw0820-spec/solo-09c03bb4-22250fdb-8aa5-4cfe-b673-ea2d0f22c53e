"""雨水井点 Shapefile 修复服务（FastAPI）。

上传 Point Shapefile 三件套（.shp/.shx/.dbf），服务端流式逐条修复：
- 可修复的坏点以 Null Shape 占原位，属性行与删除标记原样保留；
- 文件级损坏返回中文原因并拒绝导出；
- 修复结果页列出不可恢复的原记录号与原因，提供三件套 ZIP 下载。
"""

from __future__ import annotations

import os
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from .shapefile_repair import RepairError, repair_shapefile

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
JOB_ROOT = Path(os.environ.get("REPAIR_JOB_DIR", "/tmp/well_repair_jobs"))
JOB_TTL_SECONDS = 3600
MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 单文件 200 MiB 上限
ALLOWED_EXT = {"shp", "shx", "dbf"}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")

app = FastAPI(title="雨水井点图层修复", version="1.0.0")


def _purge_old_jobs() -> None:
    if not JOB_ROOT.exists():
        return
    now = time.time()
    for child in JOB_ROOT.iterdir():
        try:
            if child.is_dir() and now - child.stat().st_mtime > JOB_TTL_SECONDS:
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


def _job_dir(job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f-]{36}", job_id):
        raise HTTPException(status_code=404, detail="作业不存在")
    path = JOB_ROOT / job_id
    if not path.is_dir():
        raise HTTPException(status_code=404, detail="作业不存在或已过期")
    return path


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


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
    work = JOB_ROOT / job_id
    (work / "in").mkdir(parents=True, exist_ok=True)
    (work / "out").mkdir(parents=True, exist_ok=True)

    in_paths: dict[str, Path] = {}
    try:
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
        shutil.rmtree(work, ignore_errors=True)
        raise

    out_paths = {ext: work / "out" / f"{base}.{ext}" for ext in ALLOWED_EXT}
    try:
        result = repair_shapefile(
            str(in_paths["shp"]), str(in_paths["shx"]), str(in_paths["dbf"]),
            str(out_paths["shp"]), str(out_paths["shx"]), str(out_paths["dbf"]),
        )
    except RepairError as exc:
        shutil.rmtree(work, ignore_errors=True)
        return JSONResponse(status_code=422, content={"ok": False, "rejected": True, "reason": str(exc)})

    zip_path = work / "out" / f"{base}_repaired.zip"
    # ZIP 条目分块写入（ZIP_DEFLATED 逐文件流式压缩，输入输出均不整体驻留内存）
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for ext in ("shp", "shx", "dbf"):
            zf.write(out_paths[ext], arcname=f"{base}.{ext}")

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
        "download_url": f"/api/jobs/{job_id}/download?base={base}",
    }
    return JSONResponse(payload)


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

    def iter_chunks() -> bytes:
        with zip_path.open("rb") as f:
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    break
                yield chunk

    return StreamingResponse(
        iter_chunks(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_base}_repaired.zip"'},
    )


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}
