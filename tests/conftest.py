import pytest

from content_pipeline import db


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "data" / "pipeline.db")
    db.init(c)
    yield c
    c.close()
