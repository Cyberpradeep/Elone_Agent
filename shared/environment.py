"""Deployment environment (ELONE_ENV) and the startup safety checks that depend on it.

Some engine features exist only to make local development easy: a real local shell,
loading SOPs from markdown files, the in-memory mock Hub, demo login tokens and the
legacy server.py. Each one bypasses a production control, so outside "dev" they are
refused rather than merely discouraged.

ELONE_ENV is read on every call (not cached) so a process cannot drift from its
configuration and tests can set it per test.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from typing import List

ENV_VAR = "ELONE_ENV"


class EngineEnvironment(str, Enum):
    DEV = "dev"
    UAT = "uat"
    PROD = "prod"


class EnvironmentConfigError(RuntimeError):
    """ELONE_ENV holds a value the engine does not know. The engine must not start."""


class DevOnlyFeatureError(RuntimeError):
    """A dev-only feature was requested in uat or prod."""


class UnsafeStartupError(RuntimeError):
    """One or more dev-only features are enabled in uat or prod. The engine must not start."""

    def __init__(self, environment: EngineEnvironment, problems: List[str]):
        self.environment = environment
        self.problems = list(problems)
        super().__init__(
            f"Refusing to start in ELONE_ENV={environment.value}: " + "; ".join(self.problems)
        )


def current_env() -> EngineEnvironment:
    """The configured environment. Unset or blank means dev; anything unknown is refused."""
    raw = os.environ.get(ENV_VAR, "").strip().lower()
    if not raw:
        return EngineEnvironment.DEV
    try:
        return EngineEnvironment(raw)
    except ValueError:
        allowed = ", ".join(e.value for e in EngineEnvironment)
        raise EnvironmentConfigError(
            f"{ENV_VAR}={raw!r} is not a known environment; use one of: {allowed}"
        ) from None


def is_dev() -> bool:
    return current_env() == EngineEnvironment.DEV


def require_dev(feature_name: str) -> None:
    """Raise DevOnlyFeatureError unless running in dev."""
    env = current_env()
    if env != EngineEnvironment.DEV:
        raise DevOnlyFeatureError(
            f"{feature_name} is a dev-only feature and is refused in ELONE_ENV={env.value}"
        )


@dataclass(frozen=True)
class StartupFlags:
    """What a launcher is about to enable. Each True flag is a dev-only feature."""

    real_shell: bool = False
    markdown_sop_loading: bool = False
    mock_hub: bool = False
    demo_tokens: bool = False
    legacy_server: bool = False
    hub_public_key_configured: bool = True


def startup_problems(flags: StartupFlags) -> List[str]:
    """Every reason the flags are unsafe outside dev (empty list means safe)."""
    problems: List[str] = []
    if flags.real_shell:
        problems.append("real shell execution is enabled")
    if flags.markdown_sop_loading:
        problems.append("markdown SOP loading is enabled")
    if flags.mock_hub:
        problems.append("the mock Hub is in use")
    if flags.demo_tokens:
        problems.append("demo tokens or tokens.txt are in use")
    if flags.legacy_server:
        problems.append("the legacy server.py is enabled")
    if not flags.hub_public_key_configured:
        problems.append("the Hub public key is not configured (ELONE_HUB_PUBLIC_KEY, ELONE_HUB_KEY_ID)")
    return problems


def assert_startup_safe(flags: StartupFlags) -> EngineEnvironment:
    """Validate ELONE_ENV and, in uat/prod, refuse to start if any dev-only feature is on."""
    env = current_env()
    if env == EngineEnvironment.DEV:
        return env
    problems = startup_problems(flags)
    if problems:
        raise UnsafeStartupError(env, problems)
    return env


def hub_public_key_configured() -> bool:
    """True when both the pinned Hub key and its key id are set in the environment."""
    return bool(os.environ.get("ELONE_HUB_PUBLIC_KEY", "").strip()) and bool(
        os.environ.get("ELONE_HUB_KEY_ID", "").strip()
    )
