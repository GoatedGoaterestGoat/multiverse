"""Select the native representation from the destination's ordinary Codex settings."""
from dataclasses import dataclass
from pathlib import Path

from .. import models
from ..config import read_config
from ..plugins import merge_config
from ..storage import session_home
from . import mcp


def _enabled(value, default=False):
    if isinstance(value, dict):
        value = value.get('enabled')
    return default if value is None else value is True


def _table(value):
    return value if isinstance(value, dict) else {}


def _namespaces(config):
    result = set()
    for key in ('direct_only_tool_namespaces', 'excluded_tool_namespaces'):
        names = config.get(key, ())
        if not isinstance(names, (list, tuple)) or not all(isinstance(name, str) for name in names):
            raise ValueError(f'Invalid Codex {key}')
        result.update(names)
    return frozenset(result)


def _outside_code_mode(config):
    result = set()
    for key, entry in _table(config).items():
        omitted = _table(entry).get('omit_tools_from') or ()
        if not isinstance(omitted, (list, tuple)):
            raise ValueError('Invalid Codex omit_tools_from')
        if 'code_mode' in omitted:
            result.add(key)
    return frozenset(result)


@dataclass(frozen=True, kw_only=True)
class Target:
    model: str
    provider: str
    tool_mode: str
    multi_agent_version: str
    agent_namespace: str
    nested_agents: bool
    async_namespace: str | None
    nested_messages: bool
    nested_search: bool
    standalone_web: bool
    direct_namespaces: frozenset[str]
    direct_servers: frozenset[str]
    direct_connectors: frozenset[str]
    strict_third_party: bool
    resource_namespace: str | None = None
    mcp_prefix: bool = True
    non_prefixed_servers: frozenset[str] = frozenset()

    def use_script(self, call, *, binding=None):
        """Mirror spec_plan.rs exposure for an imported native tool payload."""
        if self.tool_mode == 'direct' or call.get('encrypted_function_args'):
            return False
        kind = call['type']
        if kind == 'tool_search_call':
            return self.nested_search and 'functions' not in self.direct_namespaces
        if kind not in ('function_call', 'custom_tool_call'):
            return False
        name = call['name']
        namespace = call.get('namespace') or 'functions'
        # Use the raw binding when available. Sanitized names cannot recover
        # an app's connector ID or distinguish colliding server names.
        binding = binding or mcp.identify(namespace, name)
        if binding is not None:
            if self.strict_third_party:
                return True
            if binding.server in self.direct_servers:
                return False
            if binding.server == 'codex_apps' and binding.connector_id in self.direct_connectors:
                return False
        if namespace in self.direct_namespaces:
            return False
        if namespace == 'functions' and name in ('exec', 'wait', 'new_context'):
            return False
        if namespace == 'clock' and name == 'sleep':
            return False
        if namespace == 'multi_agent_v1':
            # A readable imported V1 message can be replayed directly in V2/V3
            # history, but that session has no matching nested executor.
            return self.multi_agent_version == 'v1'
        if namespace in ('functions', 'message_user'):
            if name == 'request_user_input_async':
                return False
            if name == 'send_message_to_user_async':
                return self.nested_messages
        if namespace == self.agent_namespace:
            return self.multi_agent_version in ('v2', 'v3') and self.nested_agents
        return True


def resolve(*, model=None, settings=None, environment=None):
    """Explicit settings replace file defaults. Never infer a login from an environment variable."""
    if settings is None:
        home = session_home(environment or {})
        try:
            settings = read_config(Path(home)) if home else {}
        except (OSError, ValueError):
            raise ValueError('Cannot read Codex conversion settings') from None
    profile = settings.get('profile')
    if profile:
        overrides = _table(settings.get('profiles')).get(profile)
        if not isinstance(overrides, dict):
            raise ValueError('Unknown Codex configuration profile')
        settings = merge_config(settings, overrides)

    catalog = models.table()['models']
    model = model or settings.get('model') or next(item['id'] for item in catalog if item['default'])
    descriptor = next((item for item in catalog if item['id'] == model), {})
    features = _table(settings.get('features'))
    code = features.get('code_mode')
    mode = descriptor.get('tool_mode')
    if mode is None:
        if _enabled(features.get('code_mode_only')):
            mode = 'code_mode_only'
        elif _enabled(code):
            mode = 'code_mode'
        else:
            mode = 'direct'

    agents = features.get('multi_agent_v2')
    agent_config = _table(agents)
    version = descriptor.get('multi_agent_version')
    if _enabled(agents):
        version = 'v3' if version == 'v3' else 'v2'
    elif _table(settings.get('agents')).get('enabled') is False:
        version = 'disabled'
    elif version is None:
        version = 'v1' if _enabled(features.get('multi_agent'), True) else 'disabled'
    nested_agents = descriptor.get('multi_agent_tools_in_code_mode')
    if nested_agents is None:
        nested_agents = agent_config.get('non_code_mode_only') is False

    # Responses Lite has no hosted search. It enables web.run even when the
    # standalone flag is absent. A disabled search never advertises web.run.
    web = descriptor.get('use_responses_lite', False) or _enabled(features.get('standalone_web_search'))
    if settings.get('web_search') == 'disabled' or (
            settings.get('use_search_mcp') and _enabled(features.get('apps'), True)):
        web = False

    non_prefixed = features.get('non_prefixed_mcp_tool_names')
    servers = _table(non_prefixed).get('server_names') if _enabled(non_prefixed) else None
    if servers is not None and (not isinstance(servers, list) or not all(isinstance(s, str) for s in servers)):
        raise ValueError('Invalid Codex non-prefixed MCP server list')
    prefix = not _enabled(non_prefixed) or servers is not None
    resource_namespace = None
    if descriptor.get('deferred_mcp_resource_tools'):
        unprefixed = servers or ()
        if not prefix:
            unprefixed = (name for name, config in _table(settings.get('mcp_servers')).items()
                          if _enabled(_table(config).get('enabled'), True))
        if not any(map(mcp.uses_resource_namespace, unprefixed)):
            resource_namespace = 'mcp_utils'
    return Target(
        resource_namespace=resource_namespace, mcp_prefix=prefix,
        non_prefixed_servers=frozenset(servers or ()),
        model=model, provider=settings.get('model_provider', 'openai'), tool_mode=mode,
        multi_agent_version=version, agent_namespace=agent_config.get('tool_namespace', 'collaboration'),
        nested_agents=nested_agents, standalone_web=web,
        async_namespace='message_user' if descriptor.get('deferred_message_user_tools') else None,
        nested_messages=_table(features.get('send_message_to_user_async')).get('direct_only') is False,
        nested_search=bool(descriptor.get('supports_search_tool') and _enabled(features.get('code_mode_tool_search'))),
        direct_namespaces=_namespaces(_table(code)),
        direct_servers=_outside_code_mode(settings.get('mcp_servers')),
        direct_connectors=_outside_code_mode(settings.get('apps')),
        strict_third_party=mode == 'code_mode_only' and _enabled(features.get('code_mode_only_strict_3p_tools')),
    )
