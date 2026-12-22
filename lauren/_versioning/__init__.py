"""API versioning internals (private): the public surface is :mod:`lauren.versioning`.

* ``_model`` — version values, ``VERSION_NEUTRAL`` and :class:`~lauren.versioning.Deprecation`;
* ``_strategies`` — where a request carries its version, and the ``Versioning`` option;
* ``_runtime`` — the factory hooks (route expansion, policies) and the request-time selection.
"""
