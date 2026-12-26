"""Diary-reflection gating contract (gh #115, Slice 1 storage).

Read-only gate predicates for the diary subjective-testimony layer
(invariant I9).

This module deliberately implements NO compiler, importer, retrieval,
injection, or promotion behavior. Later slices (#117 compiler, #125 import,
#118 retrieval) consume these predicates; Slice 1 only ships the contract
plus the schema capability probe, so the feature-off baseline and the
kill-switch semantics are pinned by tests before any runtime consumer exists.

Gate semantics (design §3 I9):
  - The global environment kill switch and each component-specific kill
    switch win over every database flag value. No ``--force`` bypass exists.
  - A missing feature-flag row means disabled.
  - Every flag ships seeded FALSE by migration 040.
"""

from __future__ import annotations

import os
from typing import Callable, Optional

# Global kill switch: disables store, compiler, retrieval, and inject at once.
GLOBAL_KILL_ENV = "HIPPOCAMPUS_DIARY_REFLECTIONS_DISABLE"

# component -> (feature_flags.flag_name, component kill env or None)
# `inject` is a reserved disabled flag with no consumer and no component env
# switch of its own; the global switch covers it (design §3 I9, §12).
COMPONENT_GATES: dict[str, tuple[str, Optional[str]]] = {
    "store": ("diary_reflection_store",
              "HIPPOCAMPUS_DIARY_REFLECTION_STORE_DISABLE"),
    "compiler": ("diary_reflection_compiler",
                 "HIPPOCAMPUS_DIARY_REFLECTION_COMPILER_DISABLE"),
    "retrieval": ("diary_reflection_retrieval",
                  "HIPPOCAMPUS_DIARY_REFLECTION_RETRIEVAL_DISABLE"),
    "inject": ("diary_reflection_inject", None),
}

ALL_FLAG_NAMES = tuple(flag for flag, _ in COMPONENT_GATES.values())

# Exact disabled_reason seeded by migration 040. Also the conservative
# down-migration ownership predicate: 040 down deletes a flag row only while
# it still carries this exact marker and is still disabled.
SEED_DISABLED_REASON = (
    "seeded disabled by migration 040; no runtime consumer authorized")

# A flag reader returns True/False for a stored flag row, or None when the
# row is missing. Slice 1 has no runtime consumer, so the reader is injected
# by callers/tests rather than this module owning a DB connection.
FlagReader = Callable[[str], Optional[bool]]


def env_killswitch_active(component: str,
                          environ: Optional[dict] = None) -> bool:
    """True when the global or the component-specific kill switch is set.

    Matches the existing idiom (``== "1"``) used by
    HIPPOCAMPUS_DIARY_AUDIT_DISABLE and HIPPOCAMPUS_PERSONAL_INJECT_DISABLE.
    """
    if component not in COMPONENT_GATES:
        raise ValueError(f"unknown diary-reflection component: {component!r}")
    env = os.environ if environ is None else environ
    if env.get(GLOBAL_KILL_ENV) == "1":
        return True
    component_env = COMPONENT_GATES[component][1]
    return component_env is not None and env.get(component_env) == "1"


def component_enabled(component: str, flag_reader: FlagReader,
                      environ: Optional[dict] = None) -> bool:
    """The complete I9 enablement predicate for one component.

    Enabled only when: no environment kill switch is active AND the database
    flag row exists and is true. A missing row is disabled. An environment
    kill switch overrides a true database value.
    """
    if env_killswitch_active(component, environ):
        return False
    flag_name = COMPONENT_GATES[component][0]
    return flag_reader(flag_name) is True


def schema_capability_probe(cursor) -> bool:
    """Probe whether the Slice 1 schema is present (design §8.2 idiom).

    Capability gate for every future consumer: without migration 040 the
    storage layer is structurally absent and all components are disabled.
    Read-only; raises nothing on its own beyond what the cursor raises.
    """
    cursor.execute("SELECT to_regclass('personal.diary_reflections')")
    return cursor.fetchone()[0] is not None
