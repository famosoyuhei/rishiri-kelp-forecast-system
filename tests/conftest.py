"""
Shared pytest fixtures.

compute_field_grid_module: jobs/compute_field_grid.py monkeypatches start.py
module-level attributes (_fetch_open_meteo_multi, get_sea_surface_temperature),
monkeypatches open_meteo_prefetch.load_field_grid_prefetch (2026-12-05
bandwidth follow-up's in-process memoizing wrapper), and sets three
FIELD_PREFETCH_* os.environ entries -- all as *import-time* side effects, by
design (it's meant to run as a standalone GitHub Actions script, not be
imported into a shared test process alongside other start.py/
open_meteo_prefetch.py tests). Any test file that imports
jobs.compute_field_grid must use this fixture instead of a bare module-level
import, or those side effects leak into every other test module sharing this
pytest process (confirmed 2026-12-05: without restoring the first two,
test_field_cache.py's circuit-open tests silently started taking the
now-"allowed" prefetch code path instead of the live path they mock; without
restoring the third, test_open_meteo_prefetch.py's own
load_field_grid_prefetch tests started hitting this job's memoizing cache
instead of the real function -- both only when run after a test file that
bare-imported compute_field_grid).

IMPORTANT (found 2026-12-05 while chasing a *fourth* leak): the restore for
open_meteo_prefetch.load_field_grid_prefetch must target
module._real_load_field_grid_prefetch (the job module's own untouched
reference, bound at its import time before it patches anything), NOT
"whatever module._omp.load_field_grid_prefetch held right before this
fixture call re-applied the patch". jobs/compute_field_grid.py's patch is
itself an *import-time* side effect of the module body, so the very first
time this fixture lazily imports jobs.compute_field_grid, the patch has
already run by the time the import call returns -- capturing
"module._omp.load_field_grid_prefetch" at that point captures the wrapper
itself, not the true original, and every later "restore" then just
restores the wrapper forever, process-wide. That silently broke
test_open_meteo_prefetch.py's own load_field_grid_prefetch tests (direct
callers of open_meteo_prefetch.load_field_grid_prefetch, never using this
fixture) whenever they ran after any test that used this fixture: they got
served stale cache entries from the wrapper instead of exercising the real
function.
"""
import importlib
import os
import sys

import pytest

import start

_LEAKY_ENV_VARS = ("FIELD_PREFETCH_ENABLED", "FIELD_PREFETCH_TYPES", "FIELD_PREFETCH_DAYS")


@pytest.fixture
def compute_field_grid_module():
    original_fetch_multi = start._fetch_open_meteo_multi
    original_get_sst = start.get_sea_surface_temperature
    original_env = {k: os.environ.get(k) for k in _LEAKY_ENV_VARS}

    module = sys.modules.get("jobs.compute_field_grid")
    if module is None:
        module = importlib.import_module("jobs.compute_field_grid")

    # Re-apply explicitly (idempotent either way) rather than relying on the
    # module's own import-time assignment, which only runs once per process.
    start._fetch_open_meteo_multi = module._no_live_open_meteo_multi
    start.get_sea_surface_temperature = module._sst_from_prefetch
    module._omp.load_field_grid_prefetch = module.load_field_grid_prefetch
    module._field_grid_prefetch_cache.clear()
    os.environ["FIELD_PREFETCH_ENABLED"] = "true"
    os.environ["FIELD_PREFETCH_TYPES"] = ",".join(module._ALL_FIELD_TYPES)
    os.environ["FIELD_PREFETCH_DAYS"] = ",".join(str(d) for d in range(7))

    yield module

    start._fetch_open_meteo_multi = original_fetch_multi
    start.get_sea_surface_temperature = original_get_sst
    # Restore to the job module's own untouched reference (see docstring
    # above), not to a value captured after this fixture's own patch may
    # already be the only thing anyone has ever seen on this attribute.
    module._omp.load_field_grid_prefetch = module._real_load_field_grid_prefetch
    module._field_grid_prefetch_cache.clear()
    for key, value in original_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
