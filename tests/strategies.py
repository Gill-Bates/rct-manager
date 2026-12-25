#!/usr/bin/env python3
#
# tests/strategies.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Hypothesis strategies shared by the protocol property tests."""

from gillbates_rct_protocol.frames import Frame
from gillbates_rct_protocol.types import LONG_COMMANDS, PLANT_BIT, Command
from hypothesis import strategies as st


@st.composite
def frames(draw: st.DrawFn) -> Frame:
    command = draw(st.sampled_from(list(Command)))
    plant = bool(int(command) & PLANT_BIT)
    limit = 300 if command in LONG_COMMANDS else 100
    return Frame(
        command=command,
        object_id=draw(st.integers(0, 2**32 - 1)),
        payload=draw(st.binary(max_size=limit)),
        plant_address=draw(st.integers(0, 2**32 - 1)) if plant else None,
    )
