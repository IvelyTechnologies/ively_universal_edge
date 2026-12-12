#!/bin/bash

mkdir -p /recordings

# ---------------------------------------------------------------------------
# Install WireGuard (secure VPN tunnel to cloud)
# ---------------------------------------------------------------------------
echo "Installing WireGuard..."
if apt install -y wireguard wireguard-tools 2>/dev/null; then
  echo "WireGuard installed successfully"
else
  echo "WARNING: WireGuard installation failed — VPN tunnel will not be available."
  echo "  You can install it later: sudo apt install -y wireguard wireguard-tools"
fi

# Enable IP forwarding (required for VPN)
if ! grep -q "^net.ipv4.ip_forward=1" /etc/sysctl.conf 2>/dev/null; then
  echo "net.ipv4.ip_forward=1" >> /etc/sysctl.conf
  sysctl -w net.ipv4.ip_forward=1 2>/dev/null || true
fi

# Create WireGuard keys directory
mkdir -p /opt/ively/agent/wg_keys
chmod 700 /opt/ively/agent/wg_keys

# Install MediaMTX only for a fresh install. Reinstalling the Edge application
# must never replace a working MediaMTX binary or erase its live path config.
#
# Offline / local fallbacks (checked before network download):
#   IVELY_MEDIAMTX_BIN          — path to a local mediamtx executable
#   IVELY_MEDIAMTX_TGZ          — path to a local mediamtx_*.tar.gz
#   IVELY_MEDIAMTX_ARCHIVE      — alias for IVELY_MEDIAMTX_TGZ
#   installer/vendor/mediamtx_*.tar.gz — bundled archive (newest match)
#   IVELY_MEDIAMTX_OFFLINE=1 or IVELY_OFFLINE_INSTALL=1 — skip GitHub download
MEDIAMTX_DIR="${IVELY_MEDIAMTX_DIR:-/opt/ively/mediamtx}"
_install_mediamtx_from_archive() {
  # Extract archive to MEDIAMTX_DIR. Accepts a local path or /tmp download.
  local archive="$1"
  local tmp_tgz="/tmp/mediamtx-install.tar.gz"
  if [ "$archive" != "$tmp_tgz" ]; then
    cp -f "$archive" "$tmp_tgz" || {
      echo "ERROR: Failed to copy MediaMTX archive: $archive"
      exit 1
    }
  fi
  # Extract to /tmp then move the single top-level dir to MEDIAMTX_DIR
  # (avoids "mv to subdirectory of itself" when MEDIAMTX_DIR already exists)
  tar -xzf "$tmp_tgz" -C /tmp || { echo "ERROR: MediaMTX archive corrupt or invalid."; exit 1; }
  local extracted
  extracted=$(tar -tf "$tmp_tgz" | head -1 | cut -d/ -f1)
  if [ -z "$extracted" ]; then
    echo "ERROR: Unexpected MediaMTX archive layout."
    exit 1
  fi
  if [ -d "/tmp/$extracted" ] && [ "$extracted" != "." ] && [ -e "/tmp/$extracted/mediamtx" ]; then
    rm -rf "$MEDIAMTX_DIR"
    mv "/tmp/$extracted" "$MEDIAMTX_DIR"
  else
    # Tarball has no top-level dir (flat mediamtx + mediamtx.yml)
    mkdir -p "$MEDIAMTX_DIR"
    tar -xzf "$tmp_tgz" -C "$MEDIAMTX_DIR"
  fi
  rm -f "$tmp_tgz"
  chmod +x "$MEDIAMTX_DIR/mediamtx" 2>/dev/null || true
  if [ ! -x "$MEDIAMTX_DIR/mediamtx" ]; then
    echo "ERROR: MediaMTX binary missing after extract at $MEDIAMTX_DIR/mediamtx"
    exit 1
  fi
}

if [ -x "$MEDIAMTX_DIR/mediamtx" ]; then
  echo "Reusing existing MediaMTX installation at $MEDIAMTX_DIR"
elif [ -n "${IVELY_MEDIAMTX_BIN:-}" ]; then
  if [ ! -f "$IVELY_MEDIAMTX_BIN" ]; then
    echo "ERROR: IVELY_MEDIAMTX_BIN is set but not a file: $IVELY_MEDIAMTX_BIN"
    exit 1
  fi
  echo "Installing MediaMTX from local binary: $IVELY_MEDIAMTX_BIN"
  mkdir -p "$MEDIAMTX_DIR"
  cp -f "$IVELY_MEDIAMTX_BIN" "$MEDIAMTX_DIR/mediamtx"
  chmod +x "$MEDIAMTX_DIR/mediamtx"
else
  LOCAL_TGZ="${IVELY_MEDIAMTX_TGZ:-${IVELY_MEDIAMTX_ARCHIVE:-}}"
  if [ -z "$LOCAL_TGZ" ]; then
    # Newest bundled vendor archive, if present next to this installer.
    SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
    LOCAL_TGZ="$(ls -1 "$SCRIPT_DIR"/vendor/mediamtx_*.tar.gz 2>/dev/null | sort | tail -1 || true)"
  fi

  if [ -n "$LOCAL_TGZ" ]; then
    if [ ! -s "$LOCAL_TGZ" ]; then
      echo "ERROR: Local MediaMTX archive missing or empty: $LOCAL_TGZ"
      exit 1
    fi
    echo "Installing MediaMTX from local/bundled archive: $LOCAL_TGZ"
    _install_mediamtx_from_archive "$LOCAL_TGZ"
  elif [ "${IVELY_MEDIAMTX_OFFLINE:-0}" = "1" ] || [ "${IVELY_OFFLINE_INSTALL:-0}" = "1" ] \
    || [ "${IVELY_MEDIAMTX_OFFLINE:-}" = "true" ] || [ "${IVELY_OFFLINE_INSTALL:-}" = "true" ]; then
    echo "ERROR: Offline MediaMTX install requested but no local binary/archive found."
    echo "  Set IVELY_MEDIAMTX_BIN or IVELY_MEDIAMTX_TGZ, or place installer/vendor/mediamtx_*.tar.gz"
    exit 1
  else
    # Download MediaMTX — resolve latest version (assets are named mediamtx_vX.Y.Z_linux_amd64.tar.gz)
    MEDIAMTX_TGZ="/tmp/mediamtx.tar.gz"
    MEDIAMTX_TAG=""
    for i in 1 2 3; do
      if command -v curl >/dev/null 2>&1; then
        MEDIAMTX_TAG=$(curl -sL "https://api.github.com/repos/bluenviron/mediamtx/releases/latest" | grep '"tag_name"' | sed 's/.*"tag_name": *"\([^"]*\)".*/\1/')
      fi
      [ -n "$MEDIAMTX_TAG" ] && break
      echo "Resolve attempt $i failed, retrying in 2s..."
      sleep 2
    done
    if [ -z "$MEDIAMTX_TAG" ]; then
      echo "ERROR: Could not resolve MediaMTX latest release (check api.github.com)."
      echo "  Offline fallback: set IVELY_MEDIAMTX_TGZ=/path/to/mediamtx_*.tar.gz or IVELY_MEDIAMTX_BIN=/path/to/mediamtx"
      exit 1
    fi
    MEDIAMTX_URL="https://github.com/bluenviron/mediamtx/releases/download/${MEDIAMTX_TAG}/mediamtx_${MEDIAMTX_TAG}_linux_amd64.tar.gz"

    download_ok=
    for i in 1 2 3; do
      if command -v curl >/dev/null 2>&1; then
        curl -fL -o "$MEDIAMTX_TGZ" "$MEDIAMTX_URL" 2>/dev/null && [ -s "$MEDIAMTX_TGZ" ] && download_ok=1
      else
        wget -q -O "$MEDIAMTX_TGZ" "$MEDIAMTX_URL" 2>/dev/null && [ -s "$MEDIAMTX_TGZ" ] && download_ok=1
      fi
      [ -n "$download_ok" ] && break
      echo "Download attempt $i failed or empty, retrying in 3s..."
      sleep 3
    done
    if ! [ -s "$MEDIAMTX_TGZ" ]; then
      echo "ERROR: Failed to download MediaMTX (file missing or empty)."
      echo "  URL: $MEDIAMTX_URL"
      echo "  Check: 1) Device can reach github.com  2) No proxy/firewall blocking"
      echo "  Offline fallback: set IVELY_MEDIAMTX_TGZ=/path/to/mediamtx_*.tar.gz or IVELY_MEDIAMTX_BIN=/path/to/mediamtx"
      exit 1
    fi
    echo "Installing MediaMTX from downloaded archive"
    _install_mediamtx_from_archive "$MEDIAMTX_TGZ"
  fi
fi

# Create a base config only on a fresh MediaMTX install. Existing configurations
# are owned by the running Edge and must survive application upgrades.
if [ ! -s "/opt/ively/mediamtx/mediamtx.yml" ]; then
  if [ -x "/opt/ively/venv/bin/python3" ]; then
    PYTHONPATH=/opt/ively/edge /opt/ively/venv/bin/python3 -c "from agent.camera.mediamtx_writer import generate; generate([])"
  else
    PYTHONPATH=/opt/ively/edge python3 -c "from agent.camera.mediamtx_writer import generate; generate([])"
  fi
fi

chmod +x /opt/ively/edge/installer/run-ively-agent.sh
chmod +x /opt/ively/edge/installer/ensure-services-enabled.sh
cp services/*.service /etc/systemd/system/
cp services/*.target /etc/systemd/system/ 2>/dev/null || true

systemctl daemon-reload
bash /opt/ively/edge/installer/ensure-services-enabled.sh
