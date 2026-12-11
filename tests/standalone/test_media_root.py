"""The broadcast media of a standalone installation live in its data directory.

The data directory is the one of `DATABASE_PATH` (`/app/data` in Docker, a volume that
survives a container restart; `data/` of the checkout otherwise), as for the mail folder. The
shipap layout put the files at `Path(__file__).parents[4]`: above the repository in a checkout,
`/usr/local` in the Docker image.
"""

from __future__ import annotations

from pathlib import Path

from shop_bot.core.config import get_settings
from vless_shopbot_infrastructure.broadcast_media_registry import configured_media_store


def test_the_media_root_is_inside_the_configured_data_directory(running_installation):
    data = get_settings().database_path.parent.resolve()
    store = configured_media_store(running_installation.settings)
    assert store.root == data / "broadcast-media"
    assert store.root.is_dir()


def test_the_media_root_follows_the_media_dir_setting(running_installation, tmp_path):
    settings = running_installation.settings.model_copy(
        update={"media_dir": str(tmp_path / "elsewhere")}
    )
    assert configured_media_store(settings).root == tmp_path / "elsewhere"


def test_the_media_root_is_not_the_shipap_path(running_installation):
    store = configured_media_store(running_installation.settings)
    assert store.root != Path(__file__).resolve().parents[4] / ".private" / "broadcast-media"
