import json
from pathlib import Path

from agent.camera.device_info import extract_device_information, merge_device_metadata
from agent.security.vault import decrypt

VAULT_PATH = Path("/opt/ively/agent/camera.vault")


def _load_credentials():
    """Load vault credentials. Returns (user, pass) or (None, None) if vault missing."""
    if not VAULT_PATH.exists():
        return None, None
    try:
        with open(VAULT_PATH, encoding="utf-8") as f:
            vault = json.load(f)
        return decrypt(vault["user"]), decrypt(vault["password"])
    except Exception:
        return None, None


def _camera_record_from_device_info(ip: str, info, num_channels: int) -> dict:
    """Build a cams.json-compatible record with STQC hardware metadata fields."""
    record = {"ip": ip, "channels": num_channels}
    metadata = extract_device_information(info)
    merge_device_metadata(record, metadata, overwrite=True)
    # Preserve legacy consumers that only read model (may still be None).
    if "model" not in record:
        record["model"] = metadata.get("model") or "unknown"
    return record


def scan(target_ip=None, user=None, passwd=None):
    if user is None and passwd is None:
        user, passwd = _load_credentials()
    if user is None and passwd is None:
        return []
    user = user or ""
    passwd = passwd or ""
    cams = []

    from onvif import ONVIFCamera

    ips_to_scan = [target_ip] if target_ip else [f"192.168.0.{i}" for i in range(2, 254)]

    import socket

    def get_open_ports(ip):
        open_p = []
        for port in [80, 8899, 8080, 2020, 554]:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.5)
                    if s.connect_ex((ip, port)) == 0:
                        open_p.append(port)
            except Exception:
                pass
        return open_p

    for ip in ips_to_scan:
        open_ports = get_open_ports(ip)
        if not open_ports:
            if target_ip:
                print(f"Network device at {ip} did not respond on camera ports.")
            continue

        success = False
        for port in open_ports:
            try:
                cam = ONVIFCamera(ip, port, user, passwd)
                info = cam.devicemgmt.GetDeviceInformation()

                num_channels = 1
                try:
                    media = cam.create_media_service()
                    video_sources = media.GetVideoSources()
                    if video_sources and len(video_sources) > 0:
                        num_channels = len(video_sources)
                except Exception:
                    pass

                record = _camera_record_from_device_info(ip, info, num_channels)
                cams.append(record)
                make = record.get("make") or "unknown"
                model = record.get("model") or "unknown"
                print(
                    f"Found {ip} via port {port} with {num_channels} channels "
                    f"({make} {model})"
                )
                success = True
                break
            except Exception:
                # Expect false-positives (like web interfaces throwing WSDL/HTTPS parse errors)
                pass

        if not success and target_ip:
            print(f"ONVIF query failed on {ip}. Ensure ONVIF is enabled in the device settings.")
    return cams
