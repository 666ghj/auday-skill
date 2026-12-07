"""Backwards-compatible import for the previous Windows-only secret module.

The implementation now lives in `link_secrets`, which keeps the Windows
Credential Manager path and adds the Linux Secret Service backend. Existing
callers and tests can keep importing this module; new code should not.
"""

from link_secrets import (  # noqa: F401
    SERVICE,
    CredentialError,
    _target,
    backend,
    delete_secret,
    read_secret,
    save_secret,
)
