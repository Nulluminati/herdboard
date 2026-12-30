"""The environment that keeps every test away from the machine's Herdr, home folder and API keys;
`tests/conftest.py` applies it.

The home folder and the Herdr binary do not exist, so a test that needs one of them must make its own.
"""

import os

HOME = "/nonexistent/herdboard-test-home"
HERDR = "/nonexistent/herdboard-test-herdr"

# Variables that name a folder, a config file or a key of the user who runs the tests.
USER_VARIABLES = (
    "CODEX_HOME",
    "HERDBOARD_CONFIG",
    "LINEAR_API_KEY",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
)


def isolate():
    """Change this process's environment. Run it before any test."""
    for name in list(os.environ):
        # A test run inside a Herdr pane must not act on that pane, such as the board's restore record for it.
        if name in USER_VARIABLES or name.startswith("HERDR_"):
            del os.environ[name]
    os.environ["HOME"] = HOME
    os.environ["HERDR_BIN_PATH"] = HERDR
