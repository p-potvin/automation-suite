"""On-demand probe and country rotation helper for the Brume 2 PrivadoVPN exit."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Optional

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "brume2-privado.yaml"
IPIFY_URL = "https://api.ipify.org"


def load_brume2_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load config/brume2-privado.yaml and extract proxy + preset settings."""
    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    presets = data.get("presets") or {}
    privado = presets.get("brume2_privado") or {}
    residential = presets.get("brume2_residential") or {}
    proxy_cfg = data.get("proxy") or {}
    return {
        "privado_proxy": privado.get("proxy_url") or proxy_cfg.get("static_proxy_url") or "http://100.67.11.5:18898",
        "residential_proxy": residential.get("proxy_url") or "http://100.67.11.5:8888",
        "ssh_host": privado.get("ssh_host") or "root@100.67.11.5",
        "rotate_cmd": privado.get("rotate_cmd") or "/usr/local/bin/rotate-privado-vpn.sh",
    }


def probe_proxy_ip(proxy_url: str, timeout: float = 10.0) -> Optional[str]:
    """Fetch public egress IP through an HTTP proxy URL; returns None on failure."""
    handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    opener = urllib.request.build_opener(handler)
    try:
        with opener.open(IPIFY_URL, timeout=timeout) as resp:
            return resp.read().decode("utf-8").strip()
    except Exception:
        return None


def run_remote_rotator(ssh_host: str, rotate_cmd: str, args: list[str], timeout: float = 90.0) -> dict[str, Any]:
    """Execute the Brume 2 rotator script over Tailscale SSH and parse JSON output."""
    cmd = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh_host, rotate_cmd, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"Brume 2 command failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout.strip())


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage Brume 2 PrivadoVPN exit from automation-suite.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to brume2-privado.yaml")
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("status", help="Show current Brume 2 PrivadoVPN rotator state")
    sub.add_parser("probe", help="Probe both PrivadoVPN (:18898) and residential (:8888) egress IPs")

    rot = sub.add_parser("rotate", help="Rotate the Brume 2 PrivadoVPN exit on demand")
    rot.add_argument("--country", help="Specific PrivadoVPN country (e.g. Canada, Netherlands)")
    rot.add_argument("--mode", choices=("list", "all"), default="list", help="Country pool mode")
    rot.add_argument("--strategy", choices=("sequential", "random"), default="sequential", help="Selection strategy")

    ns = parser.parse_args()
    cfg = load_brume2_config(ns.config)

    if ns.action == "status":
        state = run_remote_rotator(cfg["ssh_host"], cfg["rotate_cmd"], ["--status"])
        print(json.dumps(state, indent=2))
        return 0

    if ns.action == "probe":
        priv_ip = probe_proxy_ip(cfg["privado_proxy"])
        res_ip = probe_proxy_ip(cfg["residential_proxy"])
        out = {
            "privadoProxy": cfg["privado_proxy"],
            "privadoIp": priv_ip,
            "residentialProxy": cfg["residential_proxy"],
            "residentialIp": res_ip,
            "isolated": bool(priv_ip and res_ip and priv_ip != res_ip),
        }
        print(json.dumps(out, indent=2))
        return 0 if out["privadoIp"] else 1

    if ns.action == "rotate":
        args = ["--mode", ns.mode, "--strategy", ns.strategy]
        if ns.country:
            args.extend(["--country", ns.country])
        state = run_remote_rotator(cfg["ssh_host"], cfg["rotate_cmd"], args)
        print(json.dumps(state, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
