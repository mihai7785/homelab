"""Operator settings. Everything is optional; nothing on the host is assumed."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import re

MODES = ("demo", "live")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
DEFAULT_AGENT_ADDRESS = "127.0.0.1:50051"
DEFAULT_PROXMOX_HELPER = Path.home() / ".hermes/skills/proxmox-readonly/scripts/proxmox_readonly.py"
# An ssh_config Host alias: letters, digits, dot, dash, underscore; never an option.
_SSH_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")


class ConfigError(ValueError):
    pass


def require_loopback_host(host: str) -> str:
    if host not in LOOPBACK_HOSTS:
        raise ConfigError(f"refusing to bind {host!r}: this pilot is loopback-only")
    return host


def require_loopback_address(address: str) -> str:
    """Validate a ``host:port`` gRPC target that must stay on this machine."""
    host, sep, port = address.rpartition(":")
    if not sep or not port.isdigit() or not 0 <= int(port) <= 65535:
        raise ConfigError("agent address must be host:port")
    if host != "localhost":
        try:
            if not ipaddress.ip_address(host.strip("[]")).is_loopback:
                raise ConfigError("agent address must be loopback (no remote agents)")
        except ValueError as exc:
            raise ConfigError("agent address must be loopback (no remote agents)") from exc
    return address


def validate_ssh_alias(alias: str) -> str:
    if not _SSH_ALIAS.fullmatch(alias):
        raise ConfigError("SSH alias must be a plain ssh_config Host name")
    return alias


@dataclass(frozen=True)
class Settings:
    mode: str = "demo"
    port: int = 8765
    agent_address: str = DEFAULT_AGENT_ADDRESS
    # Live-mode optional dependencies; absent ones make that source "unknown".
    proxmox_helper: Path = DEFAULT_PROXMOX_HELPER
    proxmox_python: str = "/usr/bin/python3"
    k8s_ssh_alias: str | None = None
    cache_seconds: float = 20.0
    proxmox_timeout: float = 18.0
    k8s_timeout: float = 20.0
    rpc_timeout: float = 2.0
    # Wall-clock budget for one full refresh; late sources become "unknown".
    refresh_deadline: float = 25.0

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ConfigError(f"mode must be one of {MODES}")
        if not 1 <= self.port <= 65535:
            raise ConfigError("port out of range")
        require_loopback_address(self.agent_address)
        if self.k8s_ssh_alias is not None:
            validate_ssh_alias(self.k8s_ssh_alias)

    @classmethod
    def from_env(cls, mode: str | None = None, port: int | None = None) -> "Settings":
        env = os.environ
        helper = env.get("HLCP_PROXMOX_HELPER")
        return cls(
            mode=mode or env.get("HLCP_MODE", "demo"),
            port=port if port is not None else int(env.get("HLCP_PORT", "8765")),
            agent_address=env.get("HLCP_AGENT_ADDRESS", DEFAULT_AGENT_ADDRESS),
            proxmox_helper=Path(helper).expanduser() if helper else DEFAULT_PROXMOX_HELPER,
            proxmox_python=env.get("HLCP_PROXMOX_PYTHON", "/usr/bin/python3"),
            k8s_ssh_alias=env.get("HLCP_K8S_SSH_ALIAS") or None,
        )
