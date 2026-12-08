"""Core primitives shared by sp_interop and its isolated provider shims.

Keep this package initializer free of third-party imports (PyYAML, embit) so
subprocesses running under external project virtualenvs (such as btclib-wallet)
can import stdlib-only submodules like ``sp_interop.core.psbt_maps`` directly.
"""
