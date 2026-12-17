"""Fixtures for the recorded REST contract suite.

The app runs against a throwaway SQLite database built by the legacy
`create_all` path, so the schema is the unmigrated one.
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "src" / "backend"

_tmpdir = tempfile.mkdtemp(prefix="haccp-regression-")
os.environ["DATABASE_URL"] = f"sqlite:///{_tmpdir}/regression.db"
os.environ["JWT_SECRET"] = "regression-secret"
sys.path.insert(0, str(BACKEND))
# pricing_utils and other modules read relative files from the backend directory.
os.chdir(BACKEND)


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient
    from main import app

    with TestClient(app) as c:
        yield c
