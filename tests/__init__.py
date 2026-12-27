"""Floati phase-1 tests.

FENCE-H1: importing this package pins the test process away from the
operator's real account. ``HOME`` and the XDG roots move to a scratch
directory under the real temp root before any test module, runner, or
library default resolves a path, so a test — or product code a test
exercises — can never read or delete anything under the real home.
The pre-pin home is recorded in ``REAL_HOME_BEFORE_PIN`` for fences
that must name what they kept the suite out of; ``HOME_PIN_ROOT`` is
the scratch the process was moved into.

ONE NAMED EXCEPTION, carried deliberately: the operator's per-user
Python package directory (``site.getusersitepackages()`` — e.g. the
optionally installed Pillow the capture scripts need) is appended to
``sys.path`` and ``PYTHONPATH`` before the pin, so the suite can still
IMPORT the account's installed code libraries. Every path RESOLUTION
through ``HOME``/XDG still lands in the scratch; nothing under the
operator's data trees is reachable. A test that genuinely needs a
fixture directory uses ``tests.temp_roots.REAL_TEMP_ROOT``, which is
not home-derived and is unaffected.
"""

import os
import site
import ssl
import sys
import tempfile

from tests.temp_roots import REAL_TEMP_ROOT, _PLATFORM_TEMP_ROOT
from scripts.fixture_finalizer import install as _install_fixture_finalizer

_install_fixture_finalizer(temp_root=REAL_TEMP_ROOT, platform_root=_PLATFORM_TEMP_ROOT)

# Scratch HOME does not isolate inherited provider sessions. Drop Claude
# inbox coordinates and the Codex identity that enables sender wake locking.
for _variable in (
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CODEX_THREAD_ID",
):
    os.environ.pop(_variable, None)

# Git settings of the calling shell reach every child a test starts, and the
# Codex gateway rightly refuses to run under them. A cloud agent's shell and a
# Git hook both set some.
for _variable in list(os.environ):
    if _variable in {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CEILING_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG_COUNT",
        "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_DIR", "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_REPLACE_REF_BASE", "GIT_WORK_TREE",
    } or _variable.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
        os.environ.pop(_variable)

REAL_HOME_BEFORE_PIN = os.environ.get("HOME", "")

REAL_USER_SITE = site.getusersitepackages()

HOME_PIN_ROOT = tempfile.mkdtemp(prefix="suite-home-", dir=REAL_TEMP_ROOT)

# Product code makes fixed roots directly under the native temp root (the
# worker workspace parent and the sequencer endpoint, floati/host_paths.py),
# where a real fleet on this host keeps its own. Move them beneath one root
# this process owns. The environment, not a patch, carries it, so every CLI
# child derives the same roots and a test server and client still meet. It
# sits on the platform root, not the possibly nested fixture root, so the
# sequencer socket path stays inside sockaddr_un on both platforms. A nested
# test process (a scratch server a test launches, a parallel worker) keeps
# the root it inherited: minting its own would split server from client.
# The product validates whichever value arrives and refuses a bad one.
if "FLOATI_HOST_TEMP_ROOT" not in os.environ:
    os.environ["FLOATI_HOST_TEMP_ROOT"] = tempfile.mkdtemp(prefix="fh-", dir=_PLATFORM_TEMP_ROOT)
HOST_TEMP_ROOT = os.environ["FLOATI_HOST_TEMP_ROOT"]

os.environ["HOME"] = HOME_PIN_ROOT
os.environ["XDG_CONFIG_HOME"] = os.path.join(HOME_PIN_ROOT, ".config")
os.environ["XDG_DATA_HOME"] = os.path.join(HOME_PIN_ROOT, ".local", "share")
os.environ["XDG_CACHE_HOME"] = os.path.join(HOME_PIN_ROOT, ".cache")

# FL-1b: the pinned HOME is also the one lever every fixture-spawned git
# child reads even when a test strips GIT_* from the env, so one gitconfig
# here stops git from detaching a background maintenance child that would
# outlive the fixture and race its TemporaryDirectory cleanup (FL-1's
# measured mechanism, ~35 files share the spawn shape).
with open(os.path.join(HOME_PIN_ROOT, ".gitconfig"), "w") as _gitconfig:
    _gitconfig.write("[gc]\n\tauto = 0\n\tautoDetach = false\n")

if os.path.isdir(REAL_USER_SITE) and REAL_USER_SITE not in sys.path:
    sys.path.append(REAL_USER_SITE)

_carried_pythonpath = os.environ.get("PYTHONPATH", "")
if REAL_USER_SITE not in _carried_pythonpath.split(os.pathsep):
    os.environ["PYTHONPATH"] = os.pathsep.join(
        part
        for part in (_carried_pythonpath, REAL_USER_SITE)
        if part
    )

# `cross enable` and `cross pair` refuse on a Python without TLS 1.3, such as Apple's own 3.9. Most tests of the
# journal, the key store and the stop need an enabled folder and no TLS, so they stand past that check there, as
# they stand past the closed key-store gate. tests/test_cross_tls.py runs the real check on every Python.
# The small tree that tests/test_public_export_baseline.py builds for itself has no cross_optin.
if not ssl.HAS_TLSv1_3 and os.path.exists(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "floati", "cross_optin.py")):
    from floati import cross_optin as _cross_optin

    _cross_optin.require_tls = lambda: None
