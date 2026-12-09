"""多卷存储：热切换、ENOSPC 续办、半包清除、下载保护的端到端测试。"""

from __future__ import annotations

import errno
import io
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "samples"))

import app.main as main  # noqa: E402
from app.main import app  # noqa: E402
from app.volumes import Volume, VolumeManager  # noqa: E402
from generate_samples import generate_all  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples" / "_pytest_samples"


@pytest.fixture(scope="module", autouse=True)
def _samples():
    generate_all(str(SAMPLES))
    yield


@pytest.fixture()
def vol_env(tmp_path, monkeypatch):
    """把服务的两个卷重定向到临时目录，并返回 (管理器, 主卷目录, 备用卷目录, 客户端)。"""
    primary = tmp_path / "primary"
    standby = tmp_path / "standby"
    primary.mkdir()
    standby.mkdir()
    vm = VolumeManager(
        [Volume("primary", primary, "主卷"), Volume("standby", standby, "备用卷")],
        active="primary",
    )
    monkeypatch.setattr(main, "VOLUMES", vm)
    return vm, primary, standby, TestClient(app)


def _upload(client: TestClient, case: str = "good"):
    d = SAMPLES / case
    with open(d / "wells.shp", "rb") as a, open(d / "wells.shx", "rb") as b, open(d / "wells.dbf", "rb") as c:
        return client.post(
            "/api/repair",
            files={"shp": ("wells.shp", a, "application/octet-stream"),
                   "shx": ("wells.shx", b, "application/octet-stream"),
                   "dbf": ("wells.dbf", c, "application/octet-stream")},
        )


def _job_dirs(root: Path):
    return [p for p in root.iterdir() if p.is_dir()]


def test_volume_status_reports_both_volumes(vol_env):
    vm, primary, standby, client = vol_env
    resp = client.get("/api/volumes")
    assert resp.status_code == 200
    data = resp.json()
    assert data["active"] == "primary"
    by_name = {v["name"]: v for v in data["volumes"]}
    assert by_name["primary"]["active"] is True
    assert by_name["primary"]["writable"] is True
    assert by_name["standby"]["writable"] is True
    assert by_name["primary"]["free_bytes"] > 0


def test_switch_to_standby_and_new_jobs_land_there(vol_env):
    vm, primary, standby, client = vol_env
    resp = client.post("/api/volumes/switch", json={"target": "standby"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["active"] == "standby"

    done = _upload(client)
    assert done.status_code == 200
    payload = done.json()
    assert payload["volume"] == "standby"
    job_id = payload["job_id"]
    # 工作文件与成品都落在备用卷，主卷没有该作业
    assert (standby / job_id / "out" / "wells_repaired.zip").is_file()
    assert not (primary / job_id).exists()

    # 切回主卷，新作业又落主卷
    back = client.post("/api/volumes/switch", json={"target": "primary"})
    assert back.json()["active"] == "primary"
    done2 = _upload(client)
    assert done2.json()["volume"] == "primary"
    assert (primary / done2.json()["job_id"] / "out" / "wells_repaired.zip").is_file()


def test_switch_to_unwritable_volume_fails_with_reason(vol_env):
    vm, primary, standby, client = vol_env
    # 目标路径被同名普通文件占用：既不是目录也无法创建
    bad = primary.parent / "badvol"
    bad.write_bytes(b"x")
    vm._volumes["broken"] = Volume("broken", bad, "坏卷")
    resp = client.post("/api/volumes/switch", json={"target": "broken"})
    assert resp.status_code == 422
    body = resp.json()
    assert body["ok"] is False
    assert "不可写" in body["reason"]
    assert body["active"] == "primary"  # 保持当前卷
    # 未知卷名
    resp2 = client.post("/api/volumes/switch", json={"target": "nope"})
    assert resp2.status_code == 422
    assert "未知存储卷" in resp2.json()["reason"]


def test_enospc_during_pack_falls_back_and_original_request_succeeds(vol_env, monkeypatch):
    """主卷打包时 ENOSPC：原请求仍返回修复结果与完整 ZIP 链接，成品落在备用卷。"""
    vm, primary, standby, client = vol_env
    real_pack = main._pack_zip
    calls = {"n": 0}

    def flaky_pack(out_paths, zip_path):
        calls["n"] += 1
        if calls["n"] == 1:
            # 模拟主卷写满：留下半包再抛 ENOSPC
            zip_path.parent.mkdir(parents=True, exist_ok=True)
            zip_path.write_bytes(b"PK\x03\x04 half-baked")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_pack(out_paths, zip_path)

    monkeypatch.setattr(main, "_pack_zip", flaky_pack)
    resp = _upload(client, "middle_bad")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["record_count"] == 6
    assert payload["issues"][0]["record_number"] == 3
    assert payload["fallback"]["from"] == "primary"
    assert payload["fallback"]["to"] == "standby"
    assert payload["volume"] == "standby"

    job_id = payload["job_id"]
    # 主卷残留（含半包）已清除，作业完整落在备用卷
    assert not (primary / job_id).exists()
    assert (standby / job_id / "out" / "wells_repaired.zip").is_file()
    assert not list((standby / job_id / "out").glob("*.part"))

    # 原链接直接下载到完整 ZIP（用户无需重传）
    dl = client.get(payload["download_url"])
    assert dl.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(dl.content))
    assert sorted(zf.namelist()) == ["wells.dbf", "wells.shp", "wells.shx"]
    assert zf.testzip() is None


def test_enospc_during_repair_phase_also_falls_back(vol_env, monkeypatch):
    """修复写件阶段 ENOSPC（早于打包）同样换卷续办。"""
    vm, primary, standby, client = vol_env
    real_repair = main.repair_shapefile
    calls = {"n": 0}

    def flaky_repair(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_repair(*args, **kwargs)

    monkeypatch.setattr(main, "repair_shapefile", flaky_repair)
    resp = _upload(client)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["fallback"]["to"] == "standby"
    assert (standby / payload["job_id"] / "out" / "wells_repaired.zip").is_file()


def test_enospc_on_all_volumes_fails_and_partial_not_downloadable(vol_env, monkeypatch):
    """主备卷都写不成：作业 507 失败，半成品清除，下载链接 404。"""
    vm, primary, standby, client = vol_env

    def always_full(out_paths, zip_path):
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        zip_path.write_bytes(b"PK partial junk")
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(main, "_pack_zip", always_full)
    resp = _upload(client)
    assert resp.status_code == 507
    body = resp.json()
    assert body["ok"] is False
    assert "所有存储卷均写入失败" in body["reason"]
    assert len(body["volume_errors"]) == 2

    # 两个卷都没有该作业的任何残留（半包不可下载）
    assert _job_dirs(primary) == []
    assert _job_dirs(standby) == []
    # 直接按作业号构造链接也下载不到
    dl = client.get("/api/jobs/00000000-0000-0000-0000-000000000000/download?base=wells")
    assert dl.status_code == 404


def test_upload_phase_enospc_returns_507(vol_env, monkeypatch):
    """上传落盘阶段 ENOSPC：流不可重放，返回 507 并提示换卷重传。"""
    vm, primary, standby, client = vol_env
    real_mkdir = Path.mkdir

    def full_mkdir(self, *args, **kwargs):
        if str(self).startswith(str(primary)):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", full_mkdir)
    resp = _upload(client)
    assert resp.status_code == 507
    assert "空间不足" in resp.json()["reason"]
    assert _job_dirs(primary) == []


def test_old_download_link_survives_volume_switch(vol_env):
    """保留期内切换卷后，原链接仍下载同一份 ZIP。"""
    vm, primary, standby, client = vol_env
    resp = _upload(client)
    url = resp.json()["download_url"]
    first = client.get(url)
    assert first.status_code == 200

    client.post("/api/volumes/switch", json={"target": "standby"})
    second = client.get(url)
    assert second.status_code == 200
    assert second.content == first.content  # 同一份 ZIP

    client.post("/api/volumes/switch", json={"target": "primary"})
    third = client.get(url)
    assert third.content == first.content


def test_download_in_progress_is_not_purged(vol_env, monkeypatch):
    """正在下载的包：清理任务跳过，且已打开句柄保证完整传完。"""
    vm, primary, standby, client = vol_env
    resp = _upload(client)
    payload = resp.json()
    job_id = payload["job_id"]
    url = payload["download_url"]
    job_dir = primary / job_id
    assert job_dir.is_dir()

    monkeypatch.setattr(main, "JOB_TTL_SECONDS", 0)  # 立即过期
    with client.stream("GET", url) as stream:
        assert stream.status_code == 200
        chunks = []
        it = stream.iter_bytes()
        chunks.append(next(it))  # 开始下载，只取第一块
        main._purge_old_jobs()  # 清理任务运行：活跃下载应被跳过
        assert job_dir.is_dir(), "下载中的作业不应被清理"
        for chunk in it:  # 剩余部分完整传完
            chunks.append(chunk)
    data = b"".join(chunks)
    zf = zipfile.ZipFile(io.BytesIO(data))
    assert sorted(zf.namelist()) == ["wells.dbf", "wells.shp", "wells.shx"]

    # 下载结束后再清理：作业被正常回收
    main._purge_old_jobs()
    assert not job_dir.exists()


def test_purge_cleans_expired_jobs_on_all_volumes(vol_env, monkeypatch):
    vm, primary, standby, client = vol_env
    r1 = _upload(client).json()
    client.post("/api/volumes/switch", json={"target": "standby"})
    r2 = _upload(client).json()
    assert (primary / r1["job_id"]).is_dir()
    assert (standby / r2["job_id"]).is_dir()
    monkeypatch.setattr(main, "JOB_TTL_SECONDS", 0)
    main._purge_old_jobs()
    assert not (primary / r1["job_id"]).exists()
    assert not (standby / r2["job_id"]).exists()


def test_zip_published_atomically_no_part_files_left(vol_env):
    """成功路径不残留 .part 临时包。"""
    vm, primary, standby, client = vol_env
    resp = _upload(client)
    job_id = resp.json()["job_id"]
    out = primary / job_id / "out"
    assert (out / "wells_repaired.zip").is_file()
    assert list(out.glob("*.part")) == []
