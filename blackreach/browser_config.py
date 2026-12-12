"""Browser configuration shared by the agent's execution backends."""

import os
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlparse


def starsearch_socket() -> Optional[str]:
    """Find the daemon socket without opening a connection or starting a process."""
    try:
        path = os.environ.get("STARSEARCH_SOCKET") or (
            Path.home() / ".starsearch" / "daemon.sock_path"
        ).read_text().strip()
        return path if path and Path(path).is_socket() else None
    except (OSError, ValueError):
        return None


class ProxyType(Enum):
    HTTP = "http"
    HTTPS = "https"
    SOCKS5 = "socks5"
    SOCKS4 = "socks4"


@dataclass
class ProxyConfig:
    """Options understood by either browser runtime."""

    host: str
    port: int
    proxy_type: ProxyType = ProxyType.HTTP
    username: Optional[str] = None
    password: Optional[str] = field(default=None, repr=False)
    bypass: Optional[List[str]] = None

    def to_playwright_proxy(self) -> Dict[str, Any]:
        scheme = self.proxy_type.value
        if scheme == "https":
            scheme = "http"
        server = f"{scheme}://{self.host}:{self.port}"
        result = {"server": server}
        if self.username and self.password:
            result["username"] = self.username
            result["password"] = self.password
        if self.bypass:
            result["bypass"] = ",".join(self.bypass)
        return result

    @classmethod
    def from_url(cls, url: str) -> "ProxyConfig":
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        proxy_type_map = {
            "http": ProxyType.HTTP,
            "https": ProxyType.HTTPS,
            "socks5": ProxyType.SOCKS5,
            "socks4": ProxyType.SOCKS4,
            "socks": ProxyType.SOCKS5,
        }
        return cls(
            host=parsed.hostname or "localhost",
            port=parsed.port or (1080 if "socks" in scheme else 8080),
            proxy_type=proxy_type_map.get(scheme, ProxyType.HTTP),
            username=parsed.username,
            password=parsed.password,
        )

    def __str__(self) -> str:
        auth = f"{self.username}:***@" if self.username else ""
        return f"{self.proxy_type.value}://{auth}{self.host}:{self.port}"


class ProxyRotator:
    """Keep the existing per-domain selection and health history in one place."""

    def __init__(self, proxies: Optional[List[Union[str, ProxyConfig]]] = None):
        self._proxies: List[ProxyConfig] = []
        self._current_index = 0
        self._health: Dict[str, Dict[str, Any]] = {}
        self._domain_sticky: Dict[str, str] = {}
        if proxies:
            for proxy in proxies:
                self.add_proxy(proxy)

    def add_proxy(self, proxy: Union[str, ProxyConfig]):
        if isinstance(proxy, str):
            proxy = ProxyConfig.from_url(proxy)
        self._proxies.append(proxy)
        self._health[str(proxy)] = {
            "successes": 0,
            "failures": 0,
            "last_used": None,
            "avg_response_time": 0,
            "enabled": True,
        }

    def remove_proxy(self, proxy: Union[str, ProxyConfig]):
        proxy_str = str(proxy) if isinstance(proxy, ProxyConfig) else proxy
        self._proxies = [p for p in self._proxies if str(p) != proxy_str]
        self._health.pop(proxy_str, None)

    def get_next(self, domain: Optional[str] = None) -> Optional[ProxyConfig]:
        if not self._proxies:
            return None
        if domain and domain in self._domain_sticky:
            sticky_str = self._domain_sticky[domain]
            for proxy in self._proxies:
                if str(proxy) == sticky_str and self._health[sticky_str]["enabled"]:
                    return proxy
        enabled = [p for p in self._proxies if self._health[str(p)]["enabled"]]
        if not enabled:
            for proxy_str in self._health:
                self._health[proxy_str]["enabled"] = True
            enabled = self._proxies
        if not enabled:
            return None
        self._current_index = self._current_index % len(enabled)
        proxy = enabled[self._current_index]
        self._current_index += 1
        if domain:
            self._domain_sticky[domain] = str(proxy)
        self._health[str(proxy)]["last_used"] = time.time()
        return proxy

    def report_success(self, proxy: Union[str, ProxyConfig], response_time: float = 0):
        proxy_str = str(proxy) if isinstance(proxy, ProxyConfig) else proxy
        if proxy_str in self._health:
            h = self._health[proxy_str]
            h["successes"] += 1
            total = h["successes"] + h["failures"]
            h["avg_response_time"] = (h["avg_response_time"] * (total - 1) + response_time) / total

    def report_failure(self, proxy: Union[str, ProxyConfig], disable_threshold: int = 5):
        proxy_str = str(proxy) if isinstance(proxy, ProxyConfig) else proxy
        if proxy_str in self._health:
            h = self._health[proxy_str]
            h["failures"] += 1
            rate = h["failures"] / (h["successes"] + h["failures"])
            if h["failures"] >= disable_threshold and rate > 0.5:
                h["enabled"] = False

    def get_stats(self) -> Dict[str, Any]:
        return {
            "total_proxies": len(self._proxies),
            "enabled": sum(1 for h in self._health.values() if h["enabled"]),
            "proxies": {str(p): self._health.get(str(p), {}) for p in self._proxies},
        }

    def clear_sticky_sessions(self):
        self._domain_sticky.clear()

    def __len__(self) -> int:
        return len(self._proxies)
