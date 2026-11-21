"""Startup compatibility shim; never changes installed sqlit files."""

import sys
from enum import Enum

_installed = False


def is_tested(version: str) -> bool:
    # shortcut: internal registration APIs; test this shim before upgrading sqlit.
    try:
        parts = tuple(int(part) for part in version.split(".")[:3])
    except ValueError:
        return False
    return (1, 6, 4) <= parts < (1, 8)


def install() -> None:
    global _installed
    if _installed:
        return

    from sqlit.domains.connections.domain import config
    from sqlit.domains.connections.providers.catalog import get_supported_db_types

    # Import everything that can fail on an untested host before changing sqlit's state.
    from .provider import register_providers

    original_type, original_order = config.DatabaseType, config.DATABASE_TYPE_DISPLAY_ORDER
    members = {item.name: item.value for item in original_type}
    members.update(QUERYPIE_MYSQL="querypie_mysql", QUERYPIE_POSTGRESQL="querypie_postgresql")
    extended = Enum("DatabaseType", members, type=str, module=config.__name__)
    order = [extended(item.value) for item in original_order]
    order += [extended.QUERYPIE_MYSQL, extended.QUERYPIE_POSTGRESQL]

    # Another provider may already have imported UI modules with enum aliases.
    for name, module in list(sys.modules.items()):
        if name.startswith("sqlit.") and module is not None:
            if getattr(module, "DatabaseType", None) is original_type:
                module.DatabaseType = extended
            if getattr(module, "DATABASE_TYPE_DISPLAY_ORDER", None) is original_order:
                module.DATABASE_TYPE_DISPLAY_ORDER = order

    get_supported_db_types()
    register_providers()
    _installed = True
