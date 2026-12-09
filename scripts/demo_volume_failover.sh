#!/usr/bin/env bash
# 端到端复现：主卷写满 → ENOSPC → 备用卷续办 → 腾出空间切回，全程服务进程不重启。
#
# 前置：docker（compose 插件）、curl、python3（仅标准库，用于生成大样件与校验 ZIP）。
# 用法：scripts/demo_volume_failover.sh
set -euo pipefail
cd "$(dirname "$0")/.."

CTR=well-shapefile-repair
API=http://127.0.0.1:8000
SAMPLE_DIR=$(mktemp -d /tmp/well_demo_sample.XXXXXX)
COMPOSE=(docker compose)

step() { printf '\n\033[1;34m== %s ==\033[0m\n' "$*"; }
note() { printf '\033[0;32m%s\033[0m\n' "$*"; }

cleanup() {
  rm -rf "$SAMPLE_DIR"
  docker exec "$CTR" rm -f /tmp/trace.txt 2>/dev/null || true
}
trap cleanup EXIT

step "0. 生成 10 万井点样件（in+成品约 15 MiB，超过 16 MiB 主卷的打包余量）"
python3 scripts/make_big_sample.py "$SAMPLE_DIR" 100000

step "1. docker compose 启动（主卷 16 MiB / 备用卷 64 MiB tmpfs 限容卷）"
"${COMPOSE[@]}" up -d --build
for _ in $(seq 1 60); do curl -sf "$API/api/health" >/dev/null 2>&1 && break; sleep 1; done
curl -sf "$API/api/health" >/dev/null
note "服务已健康"

PID0=$(docker inspect -f '{{.State.Pid}}' "$CTR")
note "服务进程宿主机 PID = $PID0（容器内 PID 1），RestartCount = $(docker inspect -f '{{.RestartCount}}' "$CTR")"

step "2. 卷状态（主卷 16 MiB 全空）"
curl -s "$API/api/volumes" | python3 -m json.tool

step "3. 上传井点样件 → 落在主卷"
JOB_A=$(curl -s -F "shp=@samples/data/good/wells.shp" -F "shx=@samples/data/good/wells.shx" -F "dbf=@samples/data/good/wells.dbf" "$API/api/repair" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["job_id"])')
docker exec "$CTR" ls /data/jobs
note "作业 $JOB_A 已落主卷"

step "4. 值班页/API 切到备用卷 → 新作业落备用卷 → 切回主卷"
curl -s -X POST -H 'Content-Type: application/json' -d '{"target":"standby"}' "$API/api/volumes/switch" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("切换 ok:", d["ok"], "当前卷:", d["active"])'
JOB_B=$(curl -s -F "shp=@samples/data/good/wells.shp" -F "shx=@samples/data/good/wells.shx" -F "dbf=@samples/data/good/wells.dbf" "$API/api/repair" | python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')
docker exec "$CTR" ls /data/jobs-standby
note "作业 $JOB_B 已落备用卷"
curl -s -X POST -H 'Content-Type: application/json' -d '{"target":"primary"}' "$API/api/volumes/switch" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("切回 ok:", d["ok"], "当前卷:", d["active"])'

step "5. 对服务进程挂 strace，复现主卷打包写满（ENOSPC）"
docker exec -d "$CTR" sh -c 'strace -f -tt -e trace=write -p 1 -o /tmp/trace.txt'
sleep 2
curl -s -F "shp=@$SAMPLE_DIR/wells.shp" -F "shx=@$SAMPLE_DIR/wells.shx" -F "dbf=@$SAMPLE_DIR/wells.dbf" "$API/api/repair" > /tmp/well_demo_enospc.json
python3 - <<'EOF'
import json
d = json.load(open("/tmp/well_demo_enospc.json"))
assert d["ok"], d
fb = d["fallback"]
print(f'原请求返回 ok={d["ok"]}，成品卷={d["volume"]}，ZIP={d["files"]["zip_bytes"]} 字节')
print(f'续办：{fb["from_label"]} → {fb["to_label"]}，原因：{fb["reason"]}')
print(f'下载链接：{d["download_url"]}')
EOF
JOB_C=$(python3 -c 'import json; print(json.load(open("/tmp/well_demo_enospc.json"))["job_id"])')
sleep 1
docker exec "$CTR" sh -c 'pkill -f "strace -f" || true'

step "6. strace 证据：同一 PID 在主卷写 ZIP 遇 ENOSPC，随后在备用卷重开同名包"
docker exec "$CTR" sh -c 'grep -E "ENOSPC|repaired.zip.part" /tmp/trace.txt | head -6 || echo "(容器内无 strace 日志)"'
note "↑ 可见 PID 1 先写 /data/jobs/.../wells_repaired.zip.part 返回 ENOSPC，再在 /data/jobs-standby 重开"

step "7. 主卷无半成品残留，原链接下载完整 ZIP（用户无需重传）"
docker exec "$CTR" ls /data/jobs
curl -s "$API/api/jobs/$JOB_C/download?base=wells" -o "$SAMPLE_DIR/dl.zip"
python3 - "$SAMPLE_DIR/dl.zip" <<'EOF'
import sys, zipfile
zf = zipfile.ZipFile(sys.argv[1])
assert sorted(zf.namelist()) == ["wells.dbf", "wells.shp", "wells.shx"] and zf.testzip() is None
print("ZIP 完整：三件套齐全，校验通过，", sum(i.file_size for i in zf.infolist()), "字节")
EOF

step "8. 保留期内换卷，旧链接仍下载同一份 ZIP"
SHA1=$(curl -s "$API/api/jobs/$JOB_A/download?base=wells" | sha256sum | cut -d' ' -f1)
curl -s -X POST -H 'Content-Type: application/json' -d '{"target":"standby"}' "$API/api/volumes/switch" > /dev/null
SHA2=$(curl -s "$API/api/jobs/$JOB_A/download?base=wells" | sha256sum | cut -d' ' -f1)
[ "$SHA1" = "$SHA2" ] && note "切换前后 sha256 一致：$SHA1"

step "9. 主卷填满时切回失败并说明原因（目标卷不可写，保持当前卷）"
docker exec "$CTR" sh -c 'dd if=/dev/zero of=/data/jobs/_filler.img bs=1M 2>/dev/null || true'
curl -s -X POST -H 'Content-Type: application/json' -d '{"target":"primary"}' "$API/api/volumes/switch" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("ok:", d["ok"]); print("原因:", d["reason"]); print("当前卷保持:", d["active"])'

step "10. 主备卷都写不成 → 作业 507 失败，半包不可下载"
docker exec "$CTR" sh -c 'dd if=/dev/zero of=/data/jobs-standby/_filler.img bs=1M 2>/dev/null || true'
CODE=$(curl -s -o /tmp/well_demo_507.json -w '%{http_code}' -F "shp=@samples/data/good/wells.shp" -F "shx=@samples/data/good/wells.shx" -F "dbf=@samples/data/good/wells.dbf" "$API/api/repair")
python3 - <<EOF
import json
d = json.load(open("/tmp/well_demo_507.json"))
print("HTTP $CODE，ok:", d["ok"])
print("原因:", d["reason"])
for e in d["volume_errors"]:
    print("  -", e)
EOF
note "两卷作业目录核对（只剩既有作业与 filler）："
docker exec "$CTR" sh -c 'ls /data/jobs; echo ---; ls /data/jobs-standby'

step "11. 腾出空间后切回主卷，新作业重新落主卷"
docker exec "$CTR" rm -f /data/jobs/_filler.img /data/jobs-standby/_filler.img
curl -s -X POST -H 'Content-Type: application/json' -d '{"target":"primary"}' "$API/api/volumes/switch" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("切回 ok:", d["ok"], "当前卷:", d["active"])'
JOB_D=$(curl -s -F "shp=@samples/data/good/wells.shp" -F "shx=@samples/data/good/wells.shx" -F "dbf=@samples/data/good/wells.dbf" "$API/api/repair" | python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')
docker exec "$CTR" ls /data/jobs
note "作业 $JOB_D 已落主卷"

step "12. 全程同一进程：PID 与重启次数核对"
PID1=$(docker inspect -f '{{.State.Pid}}' "$CTR")
RC=$(docker inspect -f '{{.RestartCount}}' "$CTR")
note "PID 前=$PID0 后=$PID1，RestartCount=$RC"
[ "$PID0" = "$PID1" ] && [ "$RC" = "0" ] && note "✔ 服务进程全程未重启"

echo
note "全部场景复现完成。卸载：docker compose down"
