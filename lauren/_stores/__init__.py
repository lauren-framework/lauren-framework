"""Private key-value store runtime; the public surface is :mod:`lauren.stores`.

* ``_protocol`` — the :class:`Store` protocol and shared argument checks.
* ``_memory`` — the bounded ``TTLMap`` engine and :class:`MemoryStore`.
* ``_prefixed`` — :class:`PrefixedStore`, the namespaced view.
* ``_lock`` — :class:`Lock` over ``set_if_absent`` / ``delete_if_equal``.
* ``_module`` — :class:`StoresModule`, :class:`StoreRegistry`,
  :class:`StoreToken` and the factory's Phase 2 hook.
* ``_lifecycle`` — lifecycle adoption for store wrappers.

Nothing here imports the session package, so sessions can build on it. This package
``__init__`` deliberately imports nothing: sessions and the cache import single submodules,
and two threads entering a package from both ends (package first, submodule first) would
wait for each other's import locks.
"""

from __future__ import annotations
