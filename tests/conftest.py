import pytest

from social_listening_pipeline import db


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "data" / "pipeline.db")
    db.init(c)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def clear_stop_request():
    from social_listening_pipeline import runner

    runner.reset_stop()
    yield
    runner.reset_stop()
