from app.tools.base import ToolDefinition
from app.tools.supabase_tools import supabase_execute_sql, supabase_query_sql


# Supabase SQL tools run against the server owner's project with server
# credentials, so both read and write SQL are admin-only until per-user
# credential support exists.
SQL_PLANS = frozenset({"admin"})
SQL_PARAMETERS = {
    "type": "object",
    "properties": {
        "project_id": {"type": "string"},
        "query": {"type": "string"},
    },
    "required": ["project_id", "query"],
    "additionalProperties": False,
}


def harden_supabase_sql_registry(registry) -> None:
    registry.replace(
        ToolDefinition(
            name="supabase_execute_sql",
            description="Execute SQL against Supabase Postgres with write capability.",
            handler=supabase_execute_sql,
            allowed_plans=SQL_PLANS,
            parameters=SQL_PARAMETERS,
            requires_confirmation=True,
            timeout_seconds=30,
            max_calls_per_request=2,
        )
    )
    registry.register(
        ToolDefinition(
            name="supabase_query_sql",
            description="Run a single read-only SQL statement against Supabase Postgres.",
            handler=supabase_query_sql,
            allowed_plans=SQL_PLANS,
            parameters=SQL_PARAMETERS,
            requires_confirmation=True,
            timeout_seconds=30,
            max_calls_per_request=3,
        )
    )
