# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How the platform's processes check the TLS certificates of the servers they call."""

from __future__ import annotations

import functools
import ssl
from typing import Any


def accept_private_cas_as_in_1_0() -> None:
    """Accept, in this whole process, the private CAs that Hegemony 1.0 accepted.

    Hegemony 1.0 ran on Python 3.12. From 3.13 on, Python's default TLS context
    also sets ``VERIFY_X509_STRICT``, which refuses a chain when, for example,
    its root has no key usage extension. Many company root CAs have none, and
    neither has one made with plain ``openssl req -x509``. A company cannot
    reissue its root because Hegemony moved to a newer Python, so the flag is
    taken off again. Signatures, the host name and the validity dates are still
    checked.

    The flag is taken off where it is set, and not in each client: the API and
    the worker run the clients of many plugins, an operator's own included.
    ``ssl.create_default_context`` serves httpx, email, Valkey, PostgreSQL and
    the standard library; urllib3 (requests, so Vault and WinRM) sets the flag
    itself. Call this once, when a process starts.
    """
    if getattr(ssl.create_default_context, "_accepts_1_0_cas", False):
        return
    python_default = ssl.create_default_context

    @functools.wraps(python_default)
    def create_default_context(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        context = python_default(*args, **kwargs)
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
        return context

    create_default_context._accepts_1_0_cas = True  # ty: ignore[unresolved-attribute]
    ssl.create_default_context = create_default_context  # ty: ignore[invalid-assignment]
    # What http.client and urllib.request use; the ssl module binds it at import.
    ssl._create_default_https_context = create_default_context  # ty: ignore[invalid-assignment]

    try:
        from urllib3.util import ssl_ as urllib3_ssl
    except ImportError:
        return
    urllib3_ssl.VERIFY_X509_STRICT = ssl.VerifyFlags(0)  # ty: ignore[invalid-assignment]
