import asyncio

import pytest

from app.core.plans import get_plan_policy
from app.tools.bootstrap import get_registry
from app.tools.executor import ToolExecutionError, execute_tool
from app.tools.policy import policy

# Tools that act with server-owner platform credentials (GitHub, Railway,
# Vercel, Cloudflare, Supabase tokens from the server environment). Until
# per-user credentials exist they must be admin-only, read and write alike.
PLATFORM_PREFIXES = ("github_", "railway_", "vercel_", "cloudflare_", "supabase_")
NON_ADMIN_PLANS = ("free", "pro", "max")


def _platform_tools(registry):
    return [tool for tool in registry.list() if tool.name.startswith(PLATFORM_PREFIXES)]


def test_plan_quota_matrix_is_explicit():
    assert get_plan_policy("free").daily_request_limit == 20
    assert get_plan_policy("pro").daily_request_limit == 200
    assert get_plan_policy("max").daily_request_limit == 1_000
    assert get_plan_policy("admin").daily_request_limit is None


def test_platform_tools_are_admin_only():
    registry = get_registry()
    platform_tools = _platform_tools(registry)
    assert platform_tools, "expected platform tools to be registered"

    for tool in platform_tools:
        assert tool.allowed_plans == frozenset({"admin"}), tool.name
        for plan in NON_ADMIN_PLANS:
            assert not tool.allows_plan(plan), (tool.name, plan)
        assert tool.allows_plan("admin"), tool.name


def test_platform_tools_are_invisible_to_non_admin_plans():
    registry = get_registry()

    for plan in NON_ADMIN_PLANS:
        visible_names = {tool.name for tool in policy.visible_tools(registry.list(), plan=plan)}
        assert not any(name.startswith(PLATFORM_PREFIXES) for name in visible_names), plan

    admin_visible = {tool.name for tool in policy.visible_tools(registry.list(), plan="admin")}
    assert {tool.name for tool in _platform_tools(registry)} <= admin_visible


@pytest.mark.parametrize("plan", NON_ADMIN_PLANS)
def test_platform_tool_execution_is_denied_for_non_admin(plan):
    registry = get_registry()

    with pytest.raises(ToolExecutionError, match="not available for this plan"):
        asyncio.run(
            execute_tool(
                registry,
                name="github_read_file",
                arguments={"repository": "org/repo", "path": "README.md"},
                plan=plan,
                confirmed=True,
            )
        )


def test_terminal_tools_keep_plan_gating():
    registry = get_registry()

    assert not registry.get("terminal_read_file").allows_plan("free")
    assert registry.get("terminal_read_file").allows_plan("pro")
    assert registry.get("terminal_read_file").allows_plan("max")
    assert registry.get("terminal_read_file").allows_plan("admin")
