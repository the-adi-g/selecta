"""Phase 9: validate the deploy artifacts parse and reference the right things.

A real `docker build` needs the network, so it is validated manually (see
README). These checks keep the artifacts honest offline.
"""

from __future__ import annotations

import plistlib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_compose_parses_and_mounts_config_and_data() -> None:
    data = yaml.safe_load((ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8"))
    svc = data["services"]["selecta"]
    volumes = " ".join(svc["volumes"])
    assert "/config" in volumes and "/data" in volumes
    assert svc["command"] == ["run"]


def test_dockerfile_installs_the_package_and_entrypoint() -> None:
    text = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert 'ENTRYPOINT ["selecta"]' in text
    assert "pip install ." in text


def test_systemd_units_exist() -> None:
    assert (ROOT / "deploy" / "selecta.service").exists()
    timer = (ROOT / "deploy" / "selecta.timer").read_text(encoding="utf-8")
    assert "OnUnitActiveSec" in timer


def test_launchd_plist_is_valid() -> None:
    data = plistlib.loads((ROOT / "deploy" / "com.selecta.run.plist").read_bytes())
    assert data["Label"] == "com.selecta.run"
    assert data["ProgramArguments"][-1] == "run"
