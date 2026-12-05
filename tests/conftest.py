import shutil
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.config import ROOT, Settings
from app.db import Database
from app.knowledge import KnowledgeBase
from app.llm.fake import ScriptedProvider
from app.main import create_app

TZ = ZoneInfo("America/Sao_Paulo")
# Friday, 4 December 2026, 10:00 at the clinic.
NOW = datetime(2026, 12, 4, 10, 0, tzinfo=TZ)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    kb_path = tmp_path / "knowledge.json"
    shutil.copy(ROOT / "data" / "knowledge.json", kb_path)
    return Settings(
        llm_provider="fake",
        database_path=tmp_path / "test.db",
        knowledge_path=kb_path,
        clock=lambda: NOW,
    )


@pytest.fixture
def db(settings: Settings) -> Database:
    return Database(settings.database_path)


@pytest.fixture
def kb(settings: Settings) -> KnowledgeBase:
    return KnowledgeBase(settings.knowledge_path)


@pytest.fixture
def make_client(settings: Settings):
    """Build a test client whose AI plays back the given scripted turns."""

    def _make(turns=None, **overrides):
        for key, value in overrides.items():
            setattr(settings, key, value)
        provider = ScriptedProvider(turns)
        # The admin panel's scripts send this header; the server wants it on changes.
        client = TestClient(create_app(settings, provider), headers={"X-Requested-With": "admin-panel"})
        return client, provider

    return _make
