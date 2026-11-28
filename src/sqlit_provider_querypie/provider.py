"""Use upstream schemas, registration and engine-specific SQL dialects."""

from dataclasses import replace

from sqlit.domains.connections.providers.adapter_provider import build_adapter_provider
from sqlit.domains.connections.providers.catalog import get_provider_schema, register_provider
from sqlit.domains.connections.providers.model import ProviderSpec
from sqlit.domains.connections.providers.schema_helpers import ConnectionSchema, SchemaField

MYSQL_SCHEMA = ConnectionSchema(
    db_type="querypie_mysql",
    display_name="QueryPie (MySQL)",
    supports_ssh=False,
    requires_auth=False,  # WebView login replaces sqlit's native database password prompt.
    fields=(
        SchemaField("server", "QueryPie Host", required=True, placeholder="querypie.example.com"),
        SchemaField("querypie_connection", "QueryPie Connection (name or uuid:...)", required=True),
        SchemaField("database", "Database", placeholder="(empty = connection default)"),
        SchemaField("querypie_timeout", "Request Timeout (seconds)", default="120", advanced=True),
    ),
)
POSTGRESQL_SCHEMA = replace(
    MYSQL_SCHEMA,
    db_type="querypie_postgresql",
    display_name="QueryPie (PostgreSQL)",
    fields=MYSQL_SCHEMA.fields
    + (
        SchemaField("querypie_schema", "Schema", placeholder="(empty = browse all)", advanced=True),
    ),
)


def _provider_factory(spec):
    from .adapter import QueryPieAdapter

    adapter = QueryPieAdapter(spec.db_type.removeprefix("querypie_"))
    provider = build_adapter_provider(spec, get_provider_schema(spec.db_type), adapter)
    provider.dialect = adapter.dialect
    return provider


def register_providers():
    for schema in (MYSQL_SCHEMA, POSTGRESQL_SCHEMA):
        register_provider(
            ProviderSpec(
                db_type=schema.db_type,
                display_name=schema.display_name,
                schema_path=(
                    __name__,
                    f"{schema.db_type.removeprefix('querypie_').upper()}_SCHEMA",
                ),
                supports_ssh=False,
                requires_auth=False,
                badge_label="QueryPie",
                provider_factory=_provider_factory,
            )
        )
