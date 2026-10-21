"""Tiny provider for contract tests: run with PYTHONPATH=<repo>/src."""

import sys
import time

from sp_interop.contract import ProviderRejected, serve


def reject(payload):
    raise ProviderRejected("commitment-mismatch", "unsigned tx does not match")


def boom(payload):
    raise ValueError("handler bug")


def chatty(payload):
    print("noise a library printed")
    return {"echo": payload}


serve(
    {
        "hello": lambda payload: {"capabilities": {
            "operations": ["hello", "judge"], "roles": ["judge"], "psbtVersions": [2],
            "scriptTypes": ["p2wpkh"], "features": [],
        }},
        "echo": lambda payload: {"echo": payload},
        "chatty": chatty,
        "reject": reject,
        "boom": boom,
        "exit": lambda payload: sys.exit(3),
        "sleep": lambda payload: time.sleep(30),
    },
    {"name": "fake", "version": "0", "sourceRevision": None, "artifactDigest": None},
)
