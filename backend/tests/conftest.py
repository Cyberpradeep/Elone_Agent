"""
Shared test setup.

Publishing fails closed without an Ed25519 signing key, so give the test session an ephemeral
keypair (generated here, never stored). Subprocess-isolated drivers inherit it via os.environ.
A key already set in the environment is kept. Tests that need "no key" remove it themselves.
"""

import os
import sys

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from utils.ed25519_signing import ENV_KEY_ID, ENV_PRIVATE_KEY, generate_keypair  # noqa: E402

if not os.environ.get(ENV_PRIVATE_KEY) or not os.environ.get(ENV_KEY_ID):
    _private_hex, _ = generate_keypair()
    os.environ[ENV_PRIVATE_KEY] = _private_hex
    os.environ[ENV_KEY_ID] = "test-session-key"
