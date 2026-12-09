#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
# MindIE-Motor is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

# Build the standalone Coordinator wheel from source.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
stage="$work/src"
python3 -m venv "$work/build-env"
export PATH="$work/build-env/bin:$PATH"
python -m pip install 'grpcio-tools==1.82.1' 'protobuf>=7.35.1,<8' 'setuptools>=68' wheel
mkdir -p "$stage/scripts"
python packaging/coordinator/stage_package.py "$stage"
cp scripts/generate_proto.sh "$stage/scripts/"
cp packaging/coordinator/pyproject.toml packaging/coordinator/coordinator.json LICENSE.md "$stage/"
bash "$stage/scripts/generate_proto.sh"

crate=motor/coordinator/workload_shm_rs
lib=libmindie_workload_shm.so
native="$crate/lib/$lib"
source "$root/scripts/ensure_rust.sh"
if [[ -n "${WORKLOAD_SHM_PREBUILT:-}" ]]; then
    native=$WORKLOAD_SHM_PREBUILT
    echo "Using prebuilt workload-shm: $native"
elif [[ -f "$native" ]] && ! motor_var_is_explicit_zero SKIP_WORKLOAD_SHM_BUILD; then
    echo "Using existing workload-shm (skip cargo): $native"
else
    motor_ensure_cargo
    native_target=${CARGO_TARGET_DIR:-"$root/$crate/target"}
    cargo build --release --manifest-path "$crate/Cargo.toml" --target-dir "$native_target"
    install -Dm755 "$native_target/release/$lib" "$native"
fi
install -Dm755 "$native" "$stage/coord/coordinator/workload_shm_rs/lib/$lib"
motor_prepare_kv_conductor "$root/motor/kv_conductor"
install -Dm755 motor/kv_conductor/bin/kv-conductor "$stage/coord/kv_conductor/bin/kv-conductor"
arch=$(uname -m)
printf '[bdist_wheel]\nplat_name = linux_%s\n' "$arch" > "$stage/setup.cfg"
python3 -m pip wheel --no-deps --no-build-isolation --wheel-dir "$stage/wheels" "$stage"
wheel=("$stage"/wheels/mindie_motor_coord-*.whl)
python3 - "${wheel[0]}" "$arch" <<'PY'
from email import message_from_bytes
from pathlib import Path
import sys
from zipfile import ZipFile

path, arch = sys.argv[1:]
with ZipFile(path) as wheel:
    roots = {name.split("/", 1)[0] for name in wheel.namelist()}
    stem = Path(path).name.split("-py3-")[0]
    data = [n for n in wheel.namelist() if n.startswith(stem + ".data/")]
    if data != [stem + ".data/data/share/mindie-motor-coord/coordinator.json"]:
        sys.exit(f"Unexpected wheel data files: {data}")
    if roots != {"coord", stem + ".dist-info", stem + ".data"}:
        sys.exit(f"Unexpected wheel contents: {sorted(roots)}")
    for member in ("coord/__init__.py", "coord/__main__.py", "coord/bootstrap.py"):
        wheel.getinfo(member)
    for proto in ("auth", "kv", "rpc"):
        for suffix in ("_pb2.py", "_pb2_grpc.py"):
            if not wheel.getinfo(f"coord/common/etcd/proto/{proto}{suffix}").file_size:
                sys.exit(f"Empty generated module: {proto}{suffix}")
    machine = {"aarch64": 183, "x86_64": 62}.get(arch)
    for name in ("coord/coordinator/workload_shm_rs/lib/libmindie_workload_shm.so", "coord/kv_conductor/bin/kv-conductor"):
        with wheel.open(name) as member:
            header = member.read(20)
        if len(header) != 20 or header[:6] != b"\x7fELF\x02\x01" or int.from_bytes(header[18:20], "little") != machine:
            sys.exit(f"{name} does not match Linux {arch}")
    if not (wheel.getinfo("coord/kv_conductor/bin/kv-conductor").external_attr >> 16 & 0o111):
        sys.exit("kv-conductor is not executable")
    metadata = next(name for name in wheel.namelist() if name.endswith(".dist-info/WHEEL"))
    tag = f"py3-none-linux_{arch}"
    if tag not in message_from_bytes(wheel.read(metadata)).get_all("Tag", []) or not path.endswith(f"-{tag}.whl"):
        sys.exit(f"Expected wheel platform tag {tag}")
PY
mkdir -p dist
cp "${wheel[0]}" dist/
echo "Coordinator wheel: $root/dist/${wheel[0]##*/}"
