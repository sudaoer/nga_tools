from __future__ import annotations

from copy import replace

from nga_tools.commands.types import CommandArgs, optional_int
from nga_tools.config import AppConfig, get_config
from nga_tools.network_limits import configure_network_limits


def configure_network_limits_from_args(args: CommandArgs) -> AppConfig:
    app_config = get_config()
    overrides = {
        key: value
        for key in ("api_concurrency", "image_concurrency", "audio_concurrency")
        if (value := optional_int(args, key)) is not None
    }
    if overrides:
        app_config = replace(app_config, **overrides)
    configure_network_limits(
        api_concurrency=app_config.api_concurrency,
        image_concurrency=app_config.image_concurrency,
        audio_concurrency=app_config.audio_concurrency,
    )
    return app_config
