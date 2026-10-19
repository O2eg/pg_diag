from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture()
def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture()
def content_path(repo_root: Path) -> Path:
    return repo_root / "src" / "pg_diag" / "content"


@pytest.fixture()
def service_files(tmp_path, repo_root):
    import sys
    import yaml
    from pg_diag.service.config import load_settings

    cfg = yaml.safe_load((repo_root / 'examples/service/service.yaml').read_text())
    cfg['pg_diag']['executable'] = str(Path(sys.executable).with_name('pg-diag'))
    path = tmp_path / 'service.yaml'
    path.write_text(yaml.safe_dump(cfg))
    (tmp_path / 'automation.yaml').write_text((repo_root / 'examples/service/automation.yaml').read_text())
    return load_settings(path)
