from __future__ import annotations

import re
from datetime import date

import pytest

from query_cost_splitter.generate import generate_dataset
from query_cost_splitter.store import write_dataset

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean(text: str) -> str:
    """Strip ANSI codes and collapse whitespace before asserting on CLI output."""
    return re.sub(r"\s+", " ", ANSI.sub("", text)).strip()


@pytest.fixture(scope="session")
def slice_ds():
    """Wed 2026-09-16 to Fri 2026-09-18: weekdays, and the day with the dropped SUSPEND."""
    return generate_dataset(seed=7, start=date(2026, 9, 16), days=3)


@pytest.fixture(scope="session")
def month_ds():
    return generate_dataset(seed=7)


@pytest.fixture(scope="session")
def slice_dir(tmp_path_factory, slice_ds):
    path = tmp_path_factory.mktemp("data")
    write_dataset(slice_ds, path)
    return path
