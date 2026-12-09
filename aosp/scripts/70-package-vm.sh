#!/usr/bin/env bash
# Packages the last Cuttlefish arm64 build as a VM bundle for the "Holy Cart OS" Android app,
# which boots it in QEMU on the phone (see TheMasihZn/IntellijCommunityAndroidCentral).
#
#   BASE_PRODUCT=aosp_cf_arm64_only_phone ./scripts/50-build-aosp.sh
#   BASE_PRODUCT=aosp_cf_arm64_only_phone ./scripts/70-package-vm.sh
#   -> $WORK_ROOT/out/holycart-vm-<date>.tar   (copy it to the phone's Download folder)
#
# How: Cuttlefish is started once here with its QEMU backend, which writes the disk images and
# the exact QEMU command line. vm-args.py copies the disks into the bundle and rewrites the
# command line for the phone (software CPU, no host daemons, VNC screen). Cuttlefish is then
# stopped; Android itself first boots on the phone.
#
# Needs: the Cuttlefish host packages (see README), qemu-system-arm and qemu-utils.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
source "$here/config.env"

# Screen of the virtual phone. The app scales it to the window. The default suits the
# Galaxy Z Fold inner screen at half resolution; 1080x2340 suits the cover screen.
: "${VM_X_RES:=1080}"
: "${VM_Y_RES:=1300}"
: "${VM_DPI:=240}"
: "${OUT_DIR:=$WORK_ROOT/out}"

case "$BASE_PRODUCT" in
  aosp_cf_arm64*) ;;
  *) echo "Set BASE_PRODUCT to a Cuttlefish arm64 product (aosp_cf_arm64_only_phone), build it, then rerun." >&2; exit 1;;
esac
for tool in qemu-system-aarch64 qemu-img python3; do
  command -v "$tool" >/dev/null || { echo "Missing $tool: sudo apt install qemu-system-arm qemu-utils python3" >&2; exit 1; }
done

cd "$AOSP_DIR"
set +u
source build/envsetup.sh
lunch "holy_$BASE_PRODUCT-$RELEASE-$VARIANT" >/dev/null
set -u
command -v launch_cvd >/dev/null || { echo "launch_cvd not found: install the Cuttlefish host packages." >&2; exit 1; }

stop_cvd >/dev/null 2>&1 || true
launch_cvd --daemon \
  --vm_manager=qemu_cli \
  --gpu_mode=guest_swiftshader \
  --start_webrtc=false \
  --enable_tap_devices=false \
  --enable_modem_simulator=false \
  --start_gnss_proxy=false \
  --secure_hals=guest_keymint_insecure,guest_gatekeeper_insecure \
  --setupwizard_mode=DISABLED \
  --report_anonymous_usage_stats=n \
  --cpus=4 --memory_mb=4096 \
  --x_res="$VM_X_RES" --y_res="$VM_Y_RES" --dpi="$VM_DPI" \
  "$@" &
launcher=$!

pid=""
for _ in $(seq 1 300); do
  pid="$(pgrep -n -u "$(id -u)" -f qemu-system-aarch64 || true)"
  [ -n "$pid" ] && break
  sleep 1
done
[ -n "$pid" ] || { echo "QEMU did not start; see ~/cuttlefish_runtime/launcher.log" >&2; exit 1; }
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cp "/proc/$pid/cmdline" "$work/cmdline"
echo "Captured the QEMU command line; stopping Cuttlefish."
stop_cvd || kill "$pid" || true
wait "$launcher" 2>/dev/null || true

stage="$work/bundle"
mkdir -p "$stage"
python3 "$here/scripts/vm-args.py" "$work/cmdline" "$stage"
cat > "$stage/README.txt" <<TXT
Holy Cart OS virtual machine ($BASE_PRODUCT, $(date -u +%F)).
Install it from the setup screen of the Holy Cart OS Android app.
Screen ${VM_X_RES}x${VM_Y_RES} at ${VM_DPI} dpi.
TXT

mkdir -p "$OUT_DIR"
file="$OUT_DIR/holycart-vm-$(date -u +%Y%m%d-%H%M).tar"
tar -cf "$file" -C "$stage" .
ls -lh "$file"
echo "Copy $file to the phone (Download or a HolyCart folder) and install it in the Holy Cart OS app."
