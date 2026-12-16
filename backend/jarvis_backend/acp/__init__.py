"""JARVIS ACP client layer.

K2.1 — process and protocol management
K2.2 — streaming + prompt integration (wired into api.py chat route)
K2.3 — Kiro-side lockdown manager
K2.4 — provider registration and settings
"""
from .client import AcpClient, AcpError, AcpEvent
from .models import list_kiro_models
from .protocol import KIRO_BINARY

__all__ = ["AcpClient", "AcpError", "AcpEvent", "KIRO_BINARY", "list_kiro_models"]
