"""Mock adapters for every pilot tool, plus a ready-made mock registry."""

from typing import Dict, Iterable, Optional, Tuple

from tools.adapters.mock.adapters import (
    MockBackupAPI,
    MockEmail,
    MockExternalTool,
    MockMonitoring,
    MockPagerDuty,
    MockServiceNow,
    MockShellExec,
    MockSolandra,
    MockWinRMJEA,
    create_mock_adapters,
)
from tools.adapters.mock.base import MockAdapter, MockFaultEnum
from tools.registry.registry import ToolRegistry


def build_mock_registry(
    exclude: Iterable[str] = (),
    hang_seconds: float = 0.5,
) -> Tuple[ToolRegistry, Dict[str, MockAdapter]]:
    """A ToolRegistry with every mock installed and all required scopes granted.

    exclude: tool names to leave uninstalled, e.g. ("winrm_jea",) for INC-2043.
    """
    registry = ToolRegistry()
    adapters = create_mock_adapters(hang_seconds=hang_seconds)
    skipped = set(exclude)
    for name, adapter in adapters.items():
        if name in skipped:
            continue
        scopes = {scope for op in adapter.spec.operations for scope in op.required_scopes}
        registry.register_adapter(adapter, granted_scopes=scopes)
    return registry, adapters


__all__ = [
    "MockAdapter",
    "MockBackupAPI",
    "MockEmail",
    "MockExternalTool",
    "MockFaultEnum",
    "MockMonitoring",
    "MockPagerDuty",
    "MockServiceNow",
    "MockShellExec",
    "MockSolandra",
    "MockWinRMJEA",
    "build_mock_registry",
    "create_mock_adapters",
]
