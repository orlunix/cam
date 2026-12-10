#!/bin/sh
# Build the native migration candidate separately from production packaging.
set -eu
arch=${1:-x86_64}
case "$arch" in
    x86_64) target=x86_64-unknown-linux-musl; cpu=x86-64 ;;
    aarch64|arm64) arch=aarch64; target=aarch64-unknown-linux-musl; cpu=generic ;;
    riscv64) target=riscv64gc-unknown-linux-musl; cpu=generic-rv64 ;;
    *) echo "Unsupported Linux architecture: $arch" >&2; exit 2 ;;
esac
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
workspace=$(CDPATH= cd -- "$script_dir/.." && pwd)
artifact_dir=${CAMC_CANDIDATE_DIR:-"$workspace/target/camc-candidate/$arch"}
target_dir=${CARGO_TARGET_DIR:-"$workspace/target"}
case "$target_dir" in /*) ;; *) target_dir="$workspace/$target_dir" ;; esac
cd "$workspace"
# musl is required, not a static glibc build that still needs the host's NSS.
RUSTFLAGS="${RUSTFLAGS:-} -C target-feature=+crt-static -C target-cpu=$cpu"
export RUSTFLAGS
"${CARGO:-cargo}" build --locked --release -p camc --bin camc-rs --target "$target"
binary="$target_dir/$target/release/camc-rs"
program_headers=$(readelf -lW "$binary")
dynamic_tags=$(readelf -dW "$binary")
if printf '%s\n' "$program_headers" | grep -q INTERP || printf '%s\n' "$dynamic_tags" | grep -q NEEDED; then
    echo "Refusing non-static Linux candidate: $binary" >&2
    exit 1
fi
mkdir -p "$artifact_dir"
cp "$binary" "$artifact_dir/camc-rs"
chmod 755 "$artifact_dir/camc-rs"
python3 scripts/package-camc.py "$artifact_dir/camc-rs" "$artifact_dir/camc-rs.json" "$target"
{
    printf 'status=migration-candidate\ntarget=%s\n' "$target"
    "${RUSTC:-rustc}" --version
} > "$artifact_dir/BUILD-INFO.txt"
cd "$artifact_dir"
sha256sum camc-rs camc-rs.json BUILD-INFO.txt > SHA256SUMS
printf 'Native candidate: %s/camc-rs\n' "$artifact_dir"
