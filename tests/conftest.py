from __future__ import annotations

import pytest

from clipper.config import load_config


@pytest.fixture
def cfg(tmp_path):
    """A Config rooted in a temp dir that copies the repo's real config/ files."""
    import shutil
    from pathlib import Path

    repo = Path(__file__).resolve().parent.parent
    shutil.copytree(repo / "config", tmp_path / "config")
    return load_config(tmp_path)


@pytest.fixture(scope="session")
def fixture_video(tmp_path_factory):
    """The synthetic 30s fixture, regenerated if the committed file is missing."""
    from pathlib import Path

    committed = Path(__file__).parent / "fixtures" / "cc.mp4"
    if committed.exists():
        return committed
    from tests.fixtures.make_fixture import make_fixture

    return make_fixture(tmp_path_factory.mktemp("fx") / "cc.mp4")
