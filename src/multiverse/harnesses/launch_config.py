"""Ownership and composition for persistent launch inputs."""
from dataclasses import replace
import json
import os
import shutil

from .base import PARENT_AGY, PARENT_CLAUDE, RESERVED_ENV
from .types import LaunchRefused

SCRUBBED_ENV = frozenset(('CODEX_THREAD_ID', *PARENT_CLAUDE, *PARENT_AGY))
REQUIRED_ENV = frozenset((
    'HOME', 'PATH', 'MV2_UNIVERSE', 'MV2_AGENT_ID', 'MV2_AGENT_DIR', 'MV2_LAUNCH_ID',
    'MV2_CONTROL_SOCKET', 'MV2_RUN_DIR', 'MV2_TMUX_SOCKET', 'MV2_CLI', 'MV2_PYTHON',
    'MV2_SOURCE', 'MV2_FIRST_TASK', 'MV2_SHELL_CALLBACK', 'MV2_IDENTITY_MODE',
))


def managed_environment(key, *, storage=(), adapter_keys=()):
    """Shared ownership for direct and native environment contributions."""
    return (key.startswith('MV2_') or key in RESERVED_ENV or key in SCRUBBED_ENV
            or key in storage or key in adapter_keys)


def validate_environment(adapter):
    """Check explicit schema-2 inputs, without changing inherited values or one-shot settings."""
    settings = getattr(adapter, 'settings', None)
    if not isinstance(settings, dict):
        return
    adapter_keys = getattr(adapter, 'managed_launch_environment', ())
    for key in settings.get('env', {}):
        # Adapter storage is already checked at load, including its supported config exceptions.
        if managed_environment(key, adapter_keys=adapter_keys):
            raise LaunchRefused(f'settings.env cannot set {key}. Remove it and let mv2 set or clear it.')
    storage = getattr(adapter, 'storage_env', ())
    for key in settings.get('unset_env', ()):
        if key in REQUIRED_ENV or key in storage or key in adapter_keys:
            raise LaunchRefused(f'settings.unset_env cannot remove {key}. Remove it from the list to keep the launch selection.')


def validation_environment(adapter, environment, recorded=None):
    """Effective base inputs for read-only preflight, without any plugin values."""
    spec = getattr(adapter, 'spec', {}) or {}
    absent = dict.fromkeys((*SCRUBBED_ENV, *spec.get('unset_env', ())))
    return {**environment, **absent, **spec.get('env', {}), **(recorded or {})}


def launch_executable(executable, *, workspace, environment):
    """Resolve a program as the pane would, including workspace-relative PATH entries."""
    cwd = os.path.abspath(workspace)
    if os.sep in executable:
        return shutil.which(os.path.join(cwd, executable))
    path = os.pathsep.join(os.path.join(cwd, entry) for entry in os.get_exec_path(environment))
    return shutil.which(executable, path=path)


def merge_native_settings(base, additional, *, additive=(), path=()):
    """Merge JSON objects without guessing whether a native list is additive.

    The adapter names the paths whose lists may be joined. The inputs stay
    read-only and a conflict names only the path, which may hold a secret.
    """
    merged = dict(base)
    for key, value in additional.items():
        if key not in merged:
            merged[key] = value
            continue
        previous = merged[key]
        here = (*path, key)
        if isinstance(previous, dict) and isinstance(value, dict):
            merged[key] = merge_native_settings(previous, value, additive=additive, path=here)
        elif json.dumps(previous, sort_keys=True) == json.dumps(value, sort_keys=True):
            continue
        elif here in additive and isinstance(previous, list) and isinstance(value, list):
            merged[key] = previous + value
        else:
            raise LaunchRefused(f'Conflicting native settings at {".".join(here)}. Supply one compatible value.')
    return merged


def select_command(adapter, command, *, queue_wake=False):
    """Fence fallback at both preparation passes, before a command can take input."""
    selection = command.native_mode or {}
    setting = (getattr(adapter, 'settings', None) or {}).get('inbox_bridge')
    policy = (getattr(adapter, 'bridge_policy', None)
              or ('required' if setting is True else 'plain' if setting is False else selection.get('policy')))
    mode = selection.get('mode')
    if queue_wake or policy == 'required':
        if mode == 'plain':
            reason = selection.get('fallback_reason')
            raise LaunchRefused(reason or ('Queued wake delivery requires its native bridge' if queue_wake else
                                           'settings.inbox_bridge requires the native bridge'))
        return replace(command, fallback=None) if command.fallback is not None else command
    if policy == 'plain':
        if mode == 'bridge':
            raise LaunchRefused('settings.inbox_bridge disables the native bridge')
        return replace(command, fallback=None) if command.fallback is not None else command
    return command
