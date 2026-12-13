"""Antigravity CLI launch argument classification, native settings merging and statusLine validation."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import stat
from string import Formatter

from .. import launch_config
from ..types import LaunchArguments, LaunchRefused, normalize_session_id
from . import models as agy_models


# Native settings paths whose JSON arrays may be joined across sources.
ADDITIVE_SETTINGS = frozenset((
    ('permissions', 'allow'),
    ('permissions', 'ask'),
    ('permissions', 'deny'),
))

KNOWN_EFFORTS = frozenset(('none', 'low', 'medium', 'high', 'xhigh', 'max'))

# Antigravity CLI 1.5.21 flags (Go flag package accepts both `--name` and `-name`).
_BOOL_FLAGS: Mapping[str, str] = {
    'c': 'continue',
    'continue': 'continue',
    'dangerously-skip-permissions': 'bypass',
    'sandbox': 'sandbox',
    'remote-agent': 'remote_agent',
    'h': 'exit_flag',
    'help': 'exit_flag',
    'v': 'exit_flag',
    'version': 'exit_flag',
    'disable-slash-commands': 'keep_bool',
    'new-project': 'keep_bool',
    'remote-control': 'keep_bool',
}

_VALUE_FLAGS: Mapping[str, str] = {
    'conversation': 'conversation',
    'r': 'conversation',
    'resume': 'conversation',
    'model': 'model',
    'effort': 'effort',
    'settings': 'settings',
    'prompt-interactive': 'prompt_interactive',
    'i': 'prompt_interactive',
    'print': 'print',
    'p': 'print',
    'prompt': 'print',
    'add-dir': 'keep_value',
    'agent': 'keep_value',
    'input-format': 'keep_value',
    'json-schema': 'keep_value',
    'log-file': 'keep_value',
    'mode': 'keep_value',
    'output-format': 'keep_value',
    'print-timeout': 'keep_value',
    'project': 'keep_value',
}


def strip_jsonc(text: str) -> str:
    """Strip JSONC `//` line comments, `/* ... */` block comments, and trailing commas outside strings."""
    out = []
    idx = 0
    length = len(text)
    in_string = False
    escaped = False
    while idx < length:
        ch = text[idx]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
            idx += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            idx += 1
            continue
        if ch == '/' and idx + 1 < length and text[idx + 1] == '/':
            idx += 2
            while idx < length and text[idx] not in ('\n', '\r'):
                idx += 1
            continue
        if ch == '/' and idx + 1 < length and text[idx + 1] == '*':
            end = text.find('*/', idx + 2)
            if end < 0:
                raise ValueError('Unterminated block comment in JSONC')
            out.extend('\n' for c in text[idx:end + 2] if c == '\n')
            idx = end + 2
            continue
        out.append(ch)
        idx += 1
    no_comments = ''.join(out)
    cleaned = []
    idx = 0
    length = len(no_comments)
    in_string = False
    escaped = False
    while idx < length:
        ch = no_comments[idx]
        if in_string:
            cleaned.append(ch)
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
            idx += 1
            continue
        if ch == '"':
            in_string = True
            cleaned.append(ch)
            idx += 1
            continue
        if ch == ',':
            look = idx + 1
            while look < length and no_comments[look] in ' \t\r\n':
                look += 1
            if look < length and no_comments[look] in '}]':
                idx += 1
                continue
        cleaned.append(ch)
        idx += 1
    return ''.join(cleaned)


def _parse_bool_value(raw: str, *, flag: str, source: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in ('1', 't', 'true'):
        return True
    if lowered in ('0', 'f', 'false'):
        return False
    raise LaunchRefused(f'{source}: invalid boolean value for {flag}. Use true or false.')


def _expand_operand(raw: str, *, values: Mapping[str, str] | None, workspace: Path | None) -> tuple[str, bool]:
    """Expand formatting placeholders when known, without touching literal JSON values."""
    fields = [field_name for _, field_name, _, _ in Formatter().parse(raw) if field_name is not None]
    if not fields:
        return raw.format_map({}), True
    if values is not None and set(fields) <= set(values):
        return raw.format_map(values), True
    available = dict(values) if values is not None else {}
    if workspace is not None and 'workspace' not in available:
        available['workspace'] = str(workspace)
    if set(fields) <= set(available):
        return raw.format_map(available), True
    return raw, False


def _canonical_flag(token: str) -> tuple[str | None, str | None, str | None, str | None]:
    """Classify one CLI token: returns `(kind, canonical_name, flag_display, inline_value)` or `(None, ...)`."""
    if token == '--':
        return 'separator', '--', '--', None
    if not token.startswith('-') or token == '-':
        return 'positional', None, token, None
    body = token[2:] if token.startswith('--') else token[1:]
    if not body or body.startswith('-'):
        return 'unknown', None, token, None
    name, sep, inline_val = body.partition('=')
    flag_display = (token[:2] if token.startswith('--') else token[:1]) + name
    if name in _BOOL_FLAGS:
        return _BOOL_FLAGS[name], name, flag_display, (inline_val if sep else None)
    if name in _VALUE_FLAGS:
        return _VALUE_FLAGS[name], name, flag_display, (inline_val if sep else None)
    return 'unknown', name, flag_display, (inline_val if sep else None)


@dataclass(frozen=True)
class ParsedLaunchArgs:
    """Validated user argument fragments and normalized model, effort, sandbox and settings operands."""
    kept_args: tuple[str, ...]
    settings_operands: tuple[tuple[str, str, bool], ...]  # (array_name, value, resolved)
    model: str | None
    effort: str | None
    model_from_args: bool
    effort_from_args: bool
    sandbox_on: bool


def _model_and_effort(model: str | None, effort: str | None) -> tuple[str | None, str | None]:
    """Split a known `<base>-<effort>` model spelling so equivalent spellings compare cleanly."""
    if not model:
        return None, effort
    base, embedded = agy_models.split_model_effort(model)
    if embedded is not None:
        return base, embedded
    return model, effort


def parse_explicit_arguments(
    arguments: LaunchArguments,
    *,
    mode: str,
    definition: str,
    values: Mapping[str, str] | None = None,
    workspace: Path | None = None,
    session_id: str | None = None,
    requested_model: str | None = None,
    requested_effort: str | None = None,
    explicit_effort: str | None = None,
    default_model: str | None = None,
    restricted_models: Mapping[str, object] | None = None,
) -> ParsedLaunchArgs:
    """Classify and validate user `args` and `<mode>_args` before formatting placeholders into argv."""
    kept: list[str] = []
    settings_operands: list[tuple[str, str, bool]] = []
    raw_model: str | None = None
    raw_model_source: str | None = None
    raw_effort: str | None = None
    raw_effort_source: str | None = None
    bypass = False
    explicit_sandbox: bool | None = None

    mode_key = f'{mode}_args'
    for array_name, tokens in (('args', arguments.args), (mode_key, arguments.mode_args)):
        src = f'{definition}: settings.{array_name}'
        idx = 0
        while idx < len(tokens):
            token = tokens[idx]
            kind, name, flag_display, inline_val = _canonical_flag(token)

            if kind == 'separator':
                raise LaunchRefused(
                    f'{src}: remove `--` from settings.{array_name}; Antigravity CLI rejects positional '
                    'arguments and `--` breaks mv2 launch flags.'
                )
            if kind == 'positional':
                raise LaunchRefused(
                    f'{src}: remove unexpected positional argument {token!r} from settings.{array_name}; '
                    'Antigravity CLI rejects positional arguments (use mv2 spawn --task for a prompt).'
                )
            if kind == 'unknown':
                raise LaunchRefused(
                    f'{src}: unsupported or ambiguous Antigravity CLI flag {flag_display!r} in '
                    f'settings.{array_name}. Remove it so it cannot consume or break mv2 launch flags.'
                )

            if kind in ('continue', 'bypass', 'sandbox', 'remote_agent', 'exit_flag', 'keep_bool'):
                bool_val = True if inline_val is None else _parse_bool_value(inline_val, flag=flag_display, source=src)
                if kind == 'continue':
                    if bool_val:
                        reason = (
                            f'{src}: remove {flag_display} from settings.{array_name} to use this agent\'s saved conversation.'
                            if mode == 'resume' else
                            f'{src}: remove {flag_display} from settings.{array_name} to start a fresh conversation.'
                        )
                        raise LaunchRefused(reason)
                    # Explicit `--continue=false` is a no-op; drop it.
                    idx += 1
                    continue
                if kind == 'remote_agent':
                    if bool_val:
                        raise LaunchRefused(
                            f'{src}: remove {flag_display} from settings.{array_name}; mv2 tracks local Antigravity '
                            'sessions and cannot attach to remote agents.'
                        )
                    idx += 1
                    continue
                if kind == 'exit_flag':
                    raise LaunchRefused(
                        f'{src}: remove {flag_display} from settings.{array_name}; it exits instead of starting an agent.'
                    )
                if kind == 'bypass':
                    bypass = bool_val
                elif kind == 'sandbox':
                    explicit_sandbox = bool_val
                expanded_tok, _ = _expand_operand(token, values=values, workspace=workspace)
                kept.append(expanded_tok)
                idx += 1
                continue

            # Value flag: consume inline `=val` or next token.
            if inline_val is not None:
                raw_val = inline_val
                advance = 1
            else:
                if idx + 1 >= len(tokens):
                    raise LaunchRefused(f'{src}: {flag_display} in settings.{array_name} requires a value.')
                raw_val = tokens[idx + 1]
                advance = 2

            expanded_val, resolved = _expand_operand(raw_val, values=values, workspace=workspace)

            if kind == 'prompt_interactive':
                raise LaunchRefused(
                    f'{src}: remove {flag_display} from settings.{array_name} and pass the initial prompt with '
                    'mv2 spawn --task (so workspace trust and startup tracking apply).'
                )
            if kind == 'print':
                raise LaunchRefused(
                    f'{src}: remove {flag_display} from settings.{array_name}; persistent mv2 sessions run interactively.'
                )
            if kind == 'conversation':
                if mode != 'resume':
                    raise LaunchRefused(
                        f'{src}: remove {flag_display} from settings.{array_name} to start a fresh conversation.'
                    )
                if raw_val.strip() == '{session_id}':
                    idx += advance
                    continue
                if not resolved or not session_id:
                    raise LaunchRefused(
                        f'{src}: remove {flag_display} from settings.{array_name} to use each agent\'s saved conversation.'
                    )
                try:
                    target_id = normalize_session_id(expanded_val.strip())
                    expected_id = normalize_session_id(session_id)
                except ValueError:
                    raise LaunchRefused(
                        f'{src}: remove {flag_display} from settings.{array_name}; it does not name a valid saved conversation UUID.'
                    ) from None
                if target_id != expected_id:
                    raise LaunchRefused(
                        f'{src}: remove {flag_display} from settings.{array_name} to use this agent\'s saved conversation.'
                    )
                # Identical conversation ID coalesces into mv2's single `--conversation <session_id>`.
                idx += advance
                continue

            if kind == 'settings':
                settings_operands.append((array_name, expanded_val, resolved))
                idx += advance
                continue

            if kind == 'model':
                val_text = expanded_val.strip()
                if not val_text:
                    raise LaunchRefused(f'{src}: {flag_display} in settings.{array_name} must not be empty.')
                if raw_model is not None:
                    prev_pair = _model_and_effort(raw_model, None)
                    cur_pair = _model_and_effort(val_text, None)
                    if prev_pair != cur_pair:
                        raise LaunchRefused(
                            f'{src}: conflicting {flag_display} ({val_text!r} vs {raw_model!r} from {raw_model_source}). '
                            'Keep one model or move the default to settings.model.'
                        )
                else:
                    raw_model = val_text
                    raw_model_source = f'settings.{array_name}'
                idx += advance
                continue

            if kind == 'effort':
                val_text = expanded_val.strip()
                if val_text not in KNOWN_EFFORTS:
                    raise LaunchRefused(
                        f'{src}: unsupported {flag_display} value {val_text!r} in settings.{array_name} '
                        f'(valid: {", ".join(sorted(KNOWN_EFFORTS))}).'
                    )
                if raw_effort is not None and raw_effort != val_text:
                    raise LaunchRefused(
                        f'{src}: conflicting {flag_display} ({val_text!r} vs {raw_effort!r} from {raw_effort_source}). '
                        'Keep one effort or use mv2 --effort / mv2 set-model.'
                    )
                raw_effort = val_text
                raw_effort_source = f'settings.{array_name}'
                idx += advance
                continue

            # Unrelated known value flag (`--add-dir`, `--mode`, `--log-file`, etc.): keep in original order.
            if advance == 1:
                kept.append(f'{flag_display}={expanded_val}' if resolved else token)
            else:
                kept.append(flag_display)
                kept.append(expanded_val if resolved else raw_val)
            idx += advance

    # Reconcile raw `--model` / `--effort` with mv2's requested model & effort.
    req_model = requested_model.strip() if isinstance(requested_model, str) and requested_model.strip() else None
    req_effort = requested_effort.strip() if isinstance(requested_effort, str) and requested_effort.strip() else None
    exp_effort = explicit_effort.strip() if isinstance(explicit_effort, str) and explicit_effort.strip() else None

    if raw_model is not None:
        raw_base, raw_embedded = agy_models.split_model_effort(raw_model)
        if raw_embedded is not None and raw_effort is not None and raw_embedded != raw_effort:
            raise LaunchRefused(
                f'{definition}: {raw_model_source} sets {raw_model!r} (effort {raw_embedded}) while '
                f'{raw_effort_source} sets --effort {raw_effort!r}. Use one consistent model and effort.'
            )
    else:
        raw_base, raw_embedded = None, None

    if req_model is not None:
        req_base, req_embedded = agy_models.split_model_effort(req_model)
    else:
        req_base, req_embedded = None, None

    effective_model = req_model
    effective_effort = req_effort
    model_from_args = False
    effort_from_args = False

    if raw_model is not None:
        if req_model is None:
            if raw_embedded is not None:
                effective_model = raw_base
                model_from_args = True
                if exp_effort == 'default':
                    raise LaunchRefused(
                        f'{definition}: {raw_model_source} sets effort {raw_embedded!r} via {raw_model!r}, '
                        'which conflicts with --effort default. Remove --model from '
                        f'{raw_model_source} or choose a base model.'
                    )
                if effective_effort is None:
                    effective_effort = raw_embedded
                    effort_from_args = True
                elif effective_effort != raw_embedded:
                    raise LaunchRefused(
                        f'{definition}: {raw_model_source} sets effort {raw_embedded!r} via {raw_model!r}, '
                        f'which conflicts with this launch\'s effort {effective_effort!r}. Remove it from '
                        f'{raw_model_source} or use --effort / mv2 set-model.'
                    )
            else:
                effective_model = raw_model
                model_from_args = True
        else:
            if raw_base != req_base:
                raise LaunchRefused(
                    f'{definition}: {raw_model_source} sets --model {raw_model!r}, which conflicts with '
                    f'this launch\'s model {req_model!r}. Remove --model from {raw_model_source} and set '
                    'settings.model or pass --model / mv2 set-model.'
                )
            # Same base model; check any embedded effort against requested / explicit effort.
            if exp_effort == 'default' and raw_embedded is not None:
                raise LaunchRefused(
                    f'{definition}: {raw_model_source} sets effort {raw_embedded!r} via {raw_model!r}, '
                    'which conflicts with --effort default. Remove --model from '
                    f'{raw_model_source} or choose a base model.'
                )
            req_eff_total = req_effort or req_embedded
            if raw_embedded is not None and req_eff_total is not None and raw_embedded != req_eff_total:
                raise LaunchRefused(
                    f'{definition}: {raw_model_source} sets effort {raw_embedded!r} via {raw_model!r}, '
                    f'which conflicts with this launch\'s effort {req_eff_total!r}. Remove it from '
                    f'{raw_model_source} or use --effort / mv2 set-model.'
                )
            if req_eff_total is None and raw_embedded is not None:
                effective_effort = raw_embedded
                effort_from_args = True

    if raw_effort is not None:
        if exp_effort == 'default':
            raise LaunchRefused(
                f'{definition}: {raw_effort_source} sets --effort {raw_effort!r}, which conflicts with '
                f'--effort default. Remove --effort from {raw_effort_source} to use the native default.'
            )
        existing_effort = effective_effort or (req_embedded if effective_model == req_model else raw_embedded)
        if existing_effort is None:
            effective_effort = raw_effort
            effort_from_args = True
        elif existing_effort != raw_effort:
            raise LaunchRefused(
                f'{definition}: {raw_effort_source} sets --effort {raw_effort!r}, which conflicts with '
                f'this launch\'s effort {existing_effort!r}. Remove --effort from {raw_effort_source} '
                'or use --effort / mv2 set-model.'
            )

    def_model = default_model.strip() if isinstance(default_model, str) and default_model.strip() else None
    if effective_model is None and def_model is not None:
        def_base, def_embedded = agy_models.split_model_effort(def_model)
        if effective_effort is not None and def_embedded is not None:
            effective_model = def_base
        else:
            effective_model = def_model

    if (model_from_args or effort_from_args) and isinstance(restricted_models, Mapping) and restricted_models:
        allowed_efforts: dict[str, tuple[str, ...] | None] = {}
        for key, opts in restricted_models.items():
            if not isinstance(key, str):
                continue
            checked_key = agy_models.check(key, None, None)
            canon = checked_key.model if checked_key.ok and checked_key.model else agy_models.split_model_effort(key)[0]
            effs = (
                tuple(opts['efforts'])
                if isinstance(opts, Mapping) and isinstance(opts.get('efforts'), list)
                else None
            )
            if canon:
                allowed_efforts[canon] = effs
            allowed_efforts[key] = effs
        if model_from_args:
            check_base = agy_models.split_model_effort(effective_model)[0] if effective_model else None
            if check_base not in allowed_efforts and effective_model not in allowed_efforts:
                allowed_list = ', '.join(sorted(restricted_models))
                raise LaunchRefused(
                    f'{definition}: {raw_model_source} sets --model {effective_model!r}, which is not in '
                    f'settings.models ({allowed_list}). Remove --model from {raw_model_source} or allow it in settings.models.'
                )
        if effort_from_args and effective_effort is not None:
            if effective_model is None:
                raise LaunchRefused(
                    f'{definition}: {raw_effort_source} sets --effort {effective_effort!r} without a model, '
                    'which is not allowed when settings.models restricts choices.'
                )
            check_base = agy_models.split_model_effort(effective_model)[0]
            effs = allowed_efforts.get(check_base, allowed_efforts.get(effective_model))
            if effs is not None and effective_effort not in effs:
                eff_source = raw_effort_source or raw_model_source
                raise LaunchRefused(
                    f'{definition}: {eff_source} sets effort {effective_effort!r} for {effective_model!r}, '
                    f'which is not in settings.models ({", ".join(effs)}). Remove it from {eff_source} or allow it in settings.models.'
                )

    # Checked on agy 1.5.21: exebox runs by default; `--sandbox` keeps it on even alongside
    # `--dangerously-skip-permissions` (in either flag order); `--sandbox=false` turns it off.
    sandbox_on = explicit_sandbox if explicit_sandbox is not None else (not bypass)

    return ParsedLaunchArgs(
        kept_args=tuple(kept),
        settings_operands=tuple(settings_operands),
        model=effective_model,
        effort=effective_effort,
        model_from_args=model_from_args,
        effort_from_args=effort_from_args,
        sandbox_on=sandbox_on,
    )


@dataclass(frozen=True)
class MergedExplicitSettings:
    """Merged explicit person settings (`settings.native_settings` + `--settings`) with provenance."""
    settings: dict
    sources: dict[str, str] = field(default_factory=dict)
    permission_rule_sources: dict[str, dict[str, str]] = field(default_factory=dict)
    single_legacy_file: str | None = None
    single_legacy_loaded: dict | None = None
    has_unresolved_settings: bool = False


def _load_settings_file(
    raw_value: str,
    *,
    definition: str,
    array_name: str,
    workspace: Path | None,
    home_dir: Path | None,
    forbidden_roots: Sequence[Path],
) -> tuple[dict, str]:
    setting_key = f'settings.{array_name}'
    origin = f'{definition}: {setting_key}'
    if not raw_value.strip():
        raise LaunchRefused(
            f'{origin}: Antigravity --settings requires a JSON object or file path. '
            f'Fix or remove --settings in {setting_key}.'
        )
    if raw_value == '~' or raw_value.startswith('~/'):
        base_home = home_dir if home_dir is not None else Path.home()
        rel = raw_value[2:].lstrip('/') if raw_value.startswith('~/') else ''
        candidate = base_home / rel if rel else base_home
        was_abs = True
    else:
        candidate = Path(raw_value).expanduser()
        was_abs = candidate.is_absolute()
    if not was_abs and workspace is not None:
        candidate = workspace / candidate
    source_label = raw_value if was_abs else str(candidate)
    try:
        resolved_candidate = candidate.resolve()
    except (OSError, RuntimeError) as error:
        raise LaunchRefused(
            f'{origin}: Cannot resolve Antigravity --settings file {raw_value!r}: {error}. '
            f'Fix or remove --settings in {setting_key}.'
        ) from None
    if any(resolved_candidate == root or resolved_candidate.is_relative_to(root) for root in forbidden_roots):
        raise LaunchRefused(
            f'{origin}: Antigravity --settings file cannot live inside sandbox-writable state: {raw_value!r}. '
            f'Move the file outside state/run directories or update --settings in {setting_key}.'
        )
    try:
        fd = os.open(candidate, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        raise LaunchRefused(
            f'{origin}: Antigravity --settings file does not exist: {raw_value!r}. '
            f'Create the file or fix --settings in {setting_key}.'
        ) from None
    except OSError as error:
        raise LaunchRefused(
            f'{origin}: Cannot read Antigravity --settings file {raw_value!r}: {error}. '
            f'Fix file permissions or update --settings in {setting_key}.'
        ) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchRefused(
                f'{origin}: Antigravity --settings path is not a regular file: {raw_value!r}. '
                f'Point --settings in {setting_key} to a regular JSON file or remove it.'
            )
        os.set_blocking(fd, True)
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            fd = -1
            loaded = json.loads(strip_jsonc(handle.read()))
    except LaunchRefused:
        raise
    except ValueError as error:
        raise LaunchRefused(
            f'{origin}: Cannot read Antigravity --settings file {raw_value!r}: {error}. '
            f'Fix the JSON file or update --settings in {setting_key}.'
        ) from None
    except OSError as error:
        raise LaunchRefused(
            f'{origin}: Cannot read Antigravity --settings file {raw_value!r}: {error}. '
            f'Fix file permissions or update --settings in {setting_key}.'
        ) from None
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(loaded, dict):
        raise LaunchRefused(
            f'{origin}: Antigravity --settings {raw_value!r} must be a JSON object. '
            f'Fix the file or update --settings in {setting_key}.'
        )
    return loaded, source_label


def _record_sources(
    loaded: Mapping[str, object],
    source_label: str,
    sources: dict[str, str],
    perm_rule_sources: dict[str, dict[str, str]],
) -> None:
    for key in loaded:
        sources[key] = source_label
    perms = loaded.get('permissions')
    if isinstance(perms, Mapping):
        for bucket in ('allow', 'ask', 'deny'):
            rules = perms.get(bucket)
            if isinstance(rules, list):
                bucket_map = perm_rule_sources.setdefault(bucket, {})
                for item in rules:
                    if isinstance(item, str) and item not in bucket_map:
                        bucket_map[item] = source_label


def load_and_merge_explicit_settings(
    native_settings: Mapping[str, object] | None,
    settings_operands: Sequence[tuple[str, str, bool]],
    *,
    definition: str,
    workspace: Path | None = None,
    home_dir: Path | None = None,
    forbidden_roots: Sequence[Path] = (),
    allow_unresolved: bool = False,
) -> MergedExplicitSettings:
    """Load and recursively merge `settings.native_settings` and every `--settings` operand."""
    merged: dict = {}
    sources: dict[str, str] = {}
    perm_rule_sources: dict[str, dict[str, str]] = {}
    single_legacy_file: str | None = None
    single_legacy_loaded: dict | None = None
    has_unresolved = False

    has_native = bool(native_settings)
    if has_native:
        native_copy = json.loads(json.dumps(native_settings, allow_nan=False))
        if not isinstance(native_copy, dict):
            raise LaunchRefused(f'{definition}: settings.native_settings must be a JSON object')
        native_source = f'{definition}: settings.native_settings'
        merged = native_copy
        _record_sources(native_copy, native_source, sources, perm_rule_sources)

    for idx, (array_name, raw_val, resolved) in enumerate(settings_operands):
        if not resolved:
            if not allow_unresolved:
                raise LaunchRefused(
                    f'{definition}: settings.{array_name} --settings has an unresolved placeholder '
                    '(use doubled braces for inline JSON or a supported launch placeholder).'
                )
            has_unresolved = True
            continue
        if raw_val.lstrip().startswith('{'):
            source_label = (
                f'{definition} --settings (settings.{array_name})'
                if definition.endswith('harness.json')
                else f'{definition}: settings.{array_name} --settings'
            )
            try:
                loaded = json.loads(strip_jsonc(raw_val))
            except ValueError as error:
                raise LaunchRefused(
                    f'{source_label}: invalid inline Antigravity --settings JSON: {error}. '
                    f'Fix the JSON or remove --settings in settings.{array_name}.'
                ) from None
            if not isinstance(loaded, dict):
                raise LaunchRefused(
                    f'{source_label}: Antigravity --settings must be a JSON object. '
                    f'Fix the JSON or remove --settings in settings.{array_name}.'
                )
        else:
            loaded, source_label = _load_settings_file(
                raw_val, definition=definition, array_name=array_name,
                workspace=workspace, home_dir=home_dir, forbidden_roots=forbidden_roots,
            )
            if not has_native and len(settings_operands) == 1 and idx == 0:
                single_legacy_file = source_label
                single_legacy_loaded = json.loads(json.dumps(loaded))

        if merged:
            try:
                merged = launch_config.merge_native_settings(merged, loaded, additive=ADDITIVE_SETTINGS)
            except LaunchRefused as error:
                origin_label = (
                    source_label
                    if raw_val.lstrip().startswith('{')
                    else f'{definition}: settings.{array_name} ({source_label})'
                )
                raise LaunchRefused(f'{origin_label}: {error}') from None
        else:
            merged = json.loads(json.dumps(loaded))
        _record_sources(loaded, source_label, sources, perm_rule_sources)

    return MergedExplicitSettings(
        settings=merged,
        sources=sources,
        permission_rule_sources=perm_rule_sources,
        single_legacy_file=single_legacy_file,
        single_legacy_loaded=single_legacy_loaded,
        has_unresolved_settings=has_unresolved,
    )


def validate_statusline(raw: object, *, source: str) -> dict | None:
    """Validate one Antigravity `statusLine` object; returns `None` when unset or disabled.

    Antigravity itself writes `{"type": "", "command": "", "enabled": true}` as its unset default.
    Empty or missing `command`, `null`, `{}` and `enabled: false` mean no custom status line (empty `type`
    is accepted alongside `"command"`); only genuinely malformed types or unrecognized values refuse.
    """
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise LaunchRefused(f'{source}: statusLine must be a JSON object.')
    enabled = raw.get('enabled')
    if enabled is not None and type(enabled) is not bool:
        raise LaunchRefused(f'{source}: statusLine.enabled must be true or false.')
    stack = raw.get('stack_with_default')
    if stack is not None and type(stack) is not bool:
        raise LaunchRefused(f'{source}: statusLine.stack_with_default must be true or false.')
    kind = raw.get('type')
    if kind is not None and (not isinstance(kind, str) or kind not in ('', 'command')):
        raise LaunchRefused(f'{source}: statusLine.type must be "command".')
    command = raw.get('command')
    if command is not None and (not isinstance(command, str) or '\0' in command):
        raise LaunchRefused(f'{source}: statusLine.command must be a string.')
    if enabled is False or command is None or not command.strip():
        return None
    return {'command': command, 'stack_with_default': True if stack is None else stack}


def sandbox_enabled_for_argv(argv: Sequence[str]) -> bool:
    """True unless CLI flags turn Antigravity's OS sandbox off (`--dangerously-skip-permissions` or `--sandbox=false`).

    Checked on agy 1.5.21: exebox runs by default; `--sandbox` enables the terminal sandbox even alongside
    `--dangerously-skip-permissions` (in either order).
    """
    bypass = False
    explicit_sandbox: bool | None = None
    for arg in argv[1:]:
        if arg == '--':
            break
        if arg in ('--dangerously-skip-permissions', '-dangerously-skip-permissions'):
            bypass = True
        elif arg.startswith(('--dangerously-skip-permissions=', '-dangerously-skip-permissions=')):
            val = arg.split('=', 1)[1].strip().lower()
            if val in ('1', 't', 'true'):
                bypass = True
            elif val in ('0', 'f', 'false'):
                bypass = False
        elif arg in ('--sandbox', '-sandbox'):
            explicit_sandbox = True
        elif arg.startswith(('--sandbox=', '-sandbox=')):
            val = arg.split('=', 1)[1].strip().lower()
            if val in ('1', 't', 'true'):
                explicit_sandbox = True
            elif val in ('0', 'f', 'false'):
                explicit_sandbox = False
    return explicit_sandbox if explicit_sandbox is not None else (not bypass)
