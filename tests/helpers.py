"""Test values that must not look like real secrets to a scanner."""

from __future__ import annotations

import base64


def fake_whsec(label: str) -> str:
    """A webhook signing secret in the Sent form, built at run time so no `whsec_` literal sits in the source."""
    return "whsec_" + base64.b64encode(label.encode()).decode()
