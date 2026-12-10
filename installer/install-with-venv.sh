#!/bin/bash
# Ively SmartEye™ Edge — install using a dedicated venv (optional, for dependency isolation)
# Run as root on the device. Use this if you prefer venv over system-wide pip.
set -e

# Bold cyan banner — aligned box, prominent size (top/mid/bottom same width)
_banner() {
  local B='\033[1m'
  local C='\033[36m'
  local R='\033[0m'
  local msg="$1"
  local fill_width=56
  local content_width=53
  local line pad
  line=$(printf '═%.0s' $(seq 1 "$fill_width"))
  pad=$(printf '%*s' $((content_width - ${#msg})) '')
  echo ""
  echo ""
  echo -e "${C}${B}  ╔${line}╗${R}"
  echo -e "${C}${B}  ║  ${msg}${pad}  ║${R}"
  echo -e "${C}${B}  ╚${line}╝${R}"
  echo ""
  echo ""
}

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo bash install-with-venv.sh"
  exit 1
fi

_banner "Ively SmartEye™ Unified Edge Installer (with venv)"

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
EDGE_DIR="/opt/ively/edge"
PYVENV="/opt/ively/venv/bin/python3"
STAGED=""

for item in agent/unified/runtime.py configs/unified_sources.sample.json installer/run-ively-agent.sh requirements.txt; do
  if [ ! -f "$SOURCE_DIR/$item" ]; then
    echo "Missing $item in $SOURCE_DIR. Run this installer from the extracted Universal Edge folder." >&2
    exit 2
  fi
done

if systemctl is-active --quiet analog-dvr-edge.service; then
  echo "Analog DVR Edge is active. Complete the combined-site migration before running this installer." >&2
  exit 2
fi

if [ -e "$EDGE_DIR" ] && [ ! -f "$EDGE_DIR/agent/unified/runtime.py" ]; then
  echo "Existing Edge is not Universal Edge. Back it up and migrate its sources before updating." >&2
  exit 2
fi

mkdir -p /opt/ively
STAGED="$(mktemp -d /opt/ively/edge-staged.XXXXXX)"
trap 'if [ -n "$STAGED" ] && [ -d "$STAGED" ]; then rm -rf -- "$STAGED"; fi' EXIT
cp -R "$SOURCE_DIR"/{agent,configs,installer,provision-ui,services,requirements.txt} "$STAGED/"
chmod 755 "$STAGED" "$STAGED/installer/run-ively-agent.sh"

configure_setup_service() {
  install -d /etc/systemd/system/ively-provision.service.d
  cat > /etc/systemd/system/ively-provision.service.d/20-ively-local-settings.conf <<'EOF'
[Service]
EnvironmentFile=-/opt/ively/agent/provision.env
EOF
  systemctl daemon-reload
  systemctl add-wants ively-agent.service ively-provision.service
}

if [ -d "$EDGE_DIR" ]; then
  if [ ! -x "$PYVENV" ]; then
    echo "Existing Edge virtualenv is missing at $PYVENV." >&2
    exit 2
  fi

  # Install only if this update introduces missing or changed dependencies.
  if ! cmp -s "$EDGE_DIR/requirements.txt" "$STAGED/requirements.txt"; then
    "$PYVENV" -m pip install -r "$STAGED/requirements.txt"
  fi
  (
    cd "$STAGED"
    PYTHONPATH="$STAGED" "$PYVENV" -c 'from agent.unified.config import load_config; load_config()'
  )

  configure_setup_service
  BACKUP="$(mktemp -d /opt/ively/edge-backup.XXXXXX)"
  services=(ively-agent.service)
  if systemctl is-active --quiet ively-provision.service; then
    services+=(ively-provision.service)
  fi
  systemctl stop "${services[@]}"
  if ! mv -T "$EDGE_DIR" "$BACKUP/edge"; then
    systemctl start "${services[@]}"
    exit 1
  fi
  if ! mv -T "$STAGED" "$EDGE_DIR" || ! systemctl start ively-agent.service ively-provision.service; then
    systemctl stop ively-agent.service ively-provision.service || true
    if [ -e "$EDGE_DIR" ]; then
      mv -T "$EDGE_DIR" "$BACKUP/failed-edge"
    fi
    mv -T "$BACKUP/edge" "$EDGE_DIR"
    systemctl start "${services[@]}"
    echo "Update failed. Restored previous Edge code." >&2
    exit 1
  fi
  echo "Universal Edge updated. Previous code: $BACKUP/edge"
  exit 0
fi

apt update -y
apt install -y curl python3 python3-pip python3-venv ffmpeg jq avahi-daemon

python3 -m venv /opt/ively/venv
"$PYVENV" -m pip install -r "$STAGED/requirements.txt"

mv -T "$STAGED" "$EDGE_DIR"
cd "$EDGE_DIR"
bash installer/base_install.sh

# Override systemd services to use venv Python
PYVENV="/opt/ively/venv/bin/python3"
cp services/ively-agent.service /etc/systemd/system/ively-agent.service
chmod +x /opt/ively/edge/installer/run-ively-agent.sh
cat > /etc/systemd/system/ively-provision.service << EOF
[Unit]
Description=Ively SmartEye™ Provision UI
After=network.target

[Service]
WorkingDirectory=/opt/ively/edge/provision-ui
Environment="PATH=/opt/ively/venv/bin:/usr/local/bin:/usr/bin"
ExecStart=$PYVENV -m uvicorn main:app --host 0.0.0.0 --port 2025
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
configure_setup_service
bash /opt/ively/edge/installer/ensure-services-enabled.sh
systemctl start ively-provision

# Allow ports: 2025 = provision UI, 8080 = agent/stream viewer, 51820 = WireGuard VPN
if command -v ufw >/dev/null 2>&1; then
  ufw allow 2025/tcp 2>/dev/null || true
  ufw allow 8080/tcp 2>/dev/null || true
  ufw allow 51820/udp 2>/dev/null || true
fi

# Give uvicorn time to bind; detect crash loop
sleep 5
RESTARTS=$(systemctl show ively-provision -p NRestarts --value 2>/dev/null || echo "0")
if [ -n "$RESTARTS" ] && [ "$RESTARTS" -gt 3 ]; then
  echo "WARNING: ively-provision has restarted ${RESTARTS} times (likely crashing). Check logs:"
  echo "  sudo journalctl -u ively-provision -n 40 --no-pager"
elif ! ss -tlnp 2>/dev/null | grep -q ':2025 '; then
  echo "WARNING: Port 2025 may not be listening. Check: systemctl status ively-provision"
  echo "  sudo journalctl -u ively-provision -n 40 --no-pager"
fi

echo ""
echo "=== Install complete (venv) ==="
echo "Python: /opt/ively/venv/bin/python3"
DEVICE_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
[ -z "$DEVICE_IP" ] && DEVICE_IP=$(ip -4 route get 1 2>/dev/null | awk '{print $7; exit}')
[ -z "$DEVICE_IP" ] && DEVICE_IP="<device-ip>"
echo "Open http://edge.local or http://${DEVICE_IP}:2025 to provision."
echo "After setup, stream viewer: http://${DEVICE_IP}:8080/view"
echo "If connection fails: (1) sudo journalctl -u ively-provision -n 40 --no-pager  (2) sudo ufw allow 2025/tcp"
