import os
import shutil
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Tests always run offline on the scripted model, whatever is in a local .env.
os.environ["MECENAI_MODEL"] = "scripted"

# The whole suite runs multi-tenant: the real first tenant plus the fictional example, so every test also
# proves that a second tenant does not change the first one's behaviour.
_TENANTS = Path(tempfile.mkdtemp(prefix="mecenai-tenants-"))
shutil.copytree(ROOT / "tenants" / "budzko", _TENANTS / "budzko")
shutil.copytree(ROOT / "examples" / "tenants" / "atelier-demo", _TENANTS / "atelier-demo")
os.environ["MECENAI_TENANTS_DIR"] = str(_TENANTS)
os.environ["MECENAI_DEFAULT_TENANT"] = "budzko"
for legacy in ("MECENAI_CONTACT_URL", "MECENAI_EMBED_ANCESTORS", "MECENAI_CATALOG_URL", "MECENAI_TENANT"):
    os.environ.pop(legacy, None)


@pytest.fixture(autouse=True)
def _offline_requests(tmp_path, monkeypatch):
    """No test may email a real artist or write into the repo: requests go to a temp folder, contact URLs are off."""
    from app import tools
    from app.tenants import registry

    monkeypatch.setattr(tools, "REQUESTS_DIR", tmp_path / "data")
    monkeypatch.setattr(tools, "_sent", {})
    for t in registry():
        monkeypatch.setitem(t.profile, "contact_url", "")
    yield
