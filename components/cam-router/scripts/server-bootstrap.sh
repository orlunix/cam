# Each non-comment line is a complete POSIX shell command. The Client joins
# them into one quoted shell word, including for csh/tcsh login shells.
set -eu
_cam_setup_mode=$1
_cam_setup_request=$2
_cam_setup_size=$3
_cam_setup_sha=$4
_cam_setup_server_sha=$5
_cam_setup_fail() { printf '{"setup_error":"%s"}\n' "$1"; exit 2; }
if [ "$_cam_setup_mode" = probe ]; then for _cam_setup_binary in "$HOME/.local/bin/cam-server" "$(command -v cam-server 2>/dev/null || :)"; do if [ -n "$_cam_setup_binary" ] && [ -x "$_cam_setup_binary" ] && "$_cam_setup_binary" version --json 2>/dev/null | grep -q '"native_setup"[[:space:]]*:[[:space:]]*1'; then exec "$_cam_setup_binary" _setup "$_cam_setup_request"; fi; done; _cam_setup_arch=$(uname -m); case "$_cam_setup_arch" in x86_64|aarch64|riscv64) printf '{"need_bundle":true,"target":"%s-unknown-linux-musl"}\n' "$_cam_setup_arch"; exit 0;; *) _cam_setup_fail unsupported_architecture;; esac; fi
[ "$_cam_setup_mode" = install ] || _cam_setup_fail invalid_mode
for _cam_setup_tool in mktemp cat tar sha256sum chmod rm wc tr cut; do command -v "$_cam_setup_tool" >/dev/null 2>&1 || _cam_setup_fail bootstrap_tools; done
umask 077
_cam_setup_tmp=$(mktemp -d "${TMPDIR:-/tmp}/cam-server-bootstrap.XXXXXXXX") || _cam_setup_fail setup_failed
trap 'rm -rf -- "$_cam_setup_tmp"' EXIT HUP INT TERM
cat > "$_cam_setup_tmp/bundle"
[ "$(wc -c < "$_cam_setup_tmp/bundle" | tr -d '[:space:]')" = "$_cam_setup_size" ] || _cam_setup_fail bundle_checksum
[ "$(sha256sum "$_cam_setup_tmp/bundle" | cut -d ' ' -f 1)" = "$_cam_setup_sha" ] || _cam_setup_fail bundle_checksum
# Stream one member into a fresh regular file; never extract archive paths.
tar -xOf "$_cam_setup_tmp/bundle" cam-server > "$_cam_setup_tmp/cam-server" 2>/dev/null || _cam_setup_fail invalid_bundle
[ "$(sha256sum "$_cam_setup_tmp/cam-server" | cut -d ' ' -f 1)" = "$_cam_setup_server_sha" ] || _cam_setup_fail bundle_checksum
chmod 700 "$_cam_setup_tmp/cam-server"
set +e
"$_cam_setup_tmp/cam-server" _setup "$_cam_setup_request" < "$_cam_setup_tmp/bundle"
_cam_setup_rc=$?
exit "$_cam_setup_rc"
