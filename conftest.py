"""harmonic-forge#1906: a bare `python3 -m pytest` run marks itself and every
child it spawns as a test, as `tools/run_tests.py` does for `mise run check`.

The real-store guards (harmonic-forge#865, #1555) see a test in-process by
`unittest` being imported and in a child only by the inherited
`HARMONIC_FORGE_TESTING=1`. Without this export a repo tool a test spawns
under bare pytest writes the operator's real stores. The root `pytest.ini`
makes this file load from any directory under the checkout.
"""
import os

os.environ["HARMONIC_FORGE_TESTING"] = "1"
