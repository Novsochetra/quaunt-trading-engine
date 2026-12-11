"""Fixtures for AI-layer tests (all data synthetic, see ``synthetic.py``)."""

from __future__ import annotations

import pytest

from quantlab.ai.inputs import BriefInputs
from tests.ai.synthetic import synthetic_brief_inputs


@pytest.fixture
def brief_inputs() -> BriefInputs:
    return synthetic_brief_inputs()
