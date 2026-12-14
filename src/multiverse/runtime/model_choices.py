"""Universe model choices, shared by launches, one-shot runs and catalog readers."""
from dataclasses import asdict, replace
from pathlib import Path

from ..harnesses.types import ModelCatalog, ModelCheck, ModelInfo
from ..plugins import access
from . import agent_identity, effects


class ModelChoicesError(ValueError):
    """A safe configuration/catalog diagnostic, without native file contents."""


def restricted(adapter):
    return 'models' in (getattr(adapter, 'settings', None) or {})


def operator_choice(root):
    return (access.current() is None and agent_identity.sender_actor(acting='choose a model or effort') is None
            and not agent_identity.runs_in_agent(root=root))


def valid_effort(level):
    """Check a literal effort level after resolving any request to use the native default."""
    return (isinstance(level, str) and bool(level) and level != 'default'
            and not any(char.isspace() or ord(char) < 32 for char in level))


def _problem(root, adapter, reason):
    path = Path(root) / 'harnesses' / adapter.name / 'harness.json'
    return ModelChoicesError(f'{path}: settings.models: {reason}. Fix or remove this setting')


def _catalog(adapter, environment):
    if not callable(getattr(adapter, 'models', None)):
        return None
    value = effects.call(adapter, 'models', environment=environment)
    if not isinstance(value, ModelCatalog) or any(not isinstance(item, ModelInfo) for item in value.models):
        raise ModelChoicesError(f'Harness {adapter.name} returned an invalid model catalog')
    return value


def _check(adapter, model, effort, environment, *, offered=False):
    if not callable(getattr(adapter, 'check_model', None)):
        return ModelCheck(ok=effort is None, model=model, effort=effort,
                          reason=None if effort is None else f'Harness {adapter.name} cannot validate effort')
    method = 'check_offered_model' if offered and callable(getattr(adapter, 'check_offered_model', None)) else 'check_model'
    value = effects.call(adapter, method, model, effort=effort, environment=environment)
    if not isinstance(value, ModelCheck) or type(value.ok) is not bool or type(value.verified) is not bool:
        return ModelCheck(ok=False, reason=f'Harness {adapter.name} returned an invalid model check')
    return value


def same_model(adapter, before, after, environment):
    """Keep a saved effort when the person supplies another spelling of the same model."""
    if before == after:
        return True
    if not before or not after:
        return False
    previous = _check(adapter, before, None, environment)
    selected = _check(adapter, after, None, environment)
    return previous.ok and selected.ok and previous.model is not None and previous.model == selected.model


def _policy(root, adapter, environment, full=None):
    """Resolve every entry before permitting any choice; stale entries never disappear silently."""
    setting = adapter.settings['models']
    if not isinstance(setting, dict) or not setting:
        raise _problem(root, adapter, 'expected a nonempty object of model IDs or aliases to options')
    full = _catalog(adapter, environment) if full is None else full
    if full is None or not callable(getattr(adapter, 'check_model', None)):
        raise _problem(root, adapter, 'this harness has no model catalog and checker')
    available = {item.id: item for item in full.models}
    allowed, choices = {}, {}
    for name, options in setting.items():
        if not isinstance(name, str) or not name.strip() or '\0' in name:
            raise _problem(root, adapter, 'each model must have a nonempty name without NUL')
        if not isinstance(options, dict) or set(options) - {'efforts', 'default_effort'}:
            raise _problem(root, adapter, f'{name!r} must be an object with optional efforts and default_effort')
        selected = _check(adapter, name, None, environment, offered=True)
        if not selected.ok:
            raise _problem(root, adapter, selected.reason or f'model {name!r} is not available')
        item = available.get(selected.model)
        if not selected.verified and item is None and selected.model == name.strip() and selected.effort is None:
            item = ModelInfo(id=selected.model, name=selected.model, inputs=())
        elif not selected.verified or item is None:
            raise _problem(root, adapter, selected.reason or f'model {name!r} is not in the available catalog')
        if selected.model in allowed:
            raise _problem(root, adapter, f'{name!r} names a model already listed as {selected.model!r}')
        levels = options.get('efforts', item.efforts)
        if 'efforts' in options:
            if (not isinstance(levels, list) or not levels or not all(map(valid_effort, levels))
                    or len(set(levels)) != len(levels)):
                raise _problem(root, adapter, f'{name!r}.efforts must be a nonempty list of distinct level names '
                               'without whitespace or control characters. The name "default" is reserved')
        if selected.verified:
            obsolete = [level for level in levels if level not in item.efforts]
            if obsolete:
                raise _problem(root, adapter, f'{name!r} no longer offers effort {", ".join(map(repr, obsolete))}')
            levels = tuple(level for level in item.efforts if level in levels)
        else:
            levels = tuple(levels)
        default = options.get('default_effort')
        if 'default_effort' in options and (not valid_effort(default) or default not in levels):
            raise _problem(root, adapter, f'{name!r}.default_effort must name an offered effort')
        allowed[item.id] = replace(item, efforts=levels, default_effort=default if default is not None else
                                   item.default_effort if item.default_effort in levels else None)
        choices[item.id] = options
    unverified = tuple(name for name in allowed if name not in available)
    order = [name for name in available if name in allowed] + list(unverified)
    return replace(full, models=tuple(allowed[name] for name in order),
                   free_form=False), choices, unverified


def catalog(root, adapter, *, environment):
    """The adapter's catalog in table order, narrowed only when this harness has a subset."""
    if restricted(adapter):
        return _policy(root, adapter, environment)[0]
    found = _catalog(adapter, environment)
    if found is None:
        raise ModelChoicesError(f'Harness {adapter.name} does not provide its models')
    return found


def validate_settings(root, adapter, *, environment):
    """Check the subset and configured default, and return the unverified model IDs."""
    if not restricted(adapter):
        return ()
    found, _, unverified = _policy(root, adapter, environment)
    if adapter.default_model:
        default = _check(adapter, adapter.default_model, None, environment, offered=True)
        if not default.ok or default.model not in {item.id for item in found.models}:
            raise _problem(root, adapter, f'configured settings.model {adapter.default_model!r} is outside this subset')
    return unverified


def check(root, adapter, model, *, effort=None, environment, allow_model=False, allow_effort=False, use_default=False):
    """Validate requested choices, without claiming native defaults or served settings are observed."""
    narrowed = restricted(adapter)
    try:
        policy = _policy(root, adapter, environment) if narrowed else None
    except ModelChoicesError as error:
        return ModelCheck(ok=False, model=model, effort=effort, verified=True, reason=str(error))
    names = ', '.join(adapter.settings['models']) if narrowed else ''
    if not model:
        if narrowed:
            return ModelCheck(ok=False, reason=f'Choose a model from {names}; the native default cannot be verified '
                              f'against {Path(root) / "harnesses" / adapter.name / "harness.json"}')
        if effort is None:
            return ModelCheck(ok=True)
    found = _check(adapter, model, effort, environment, offered=narrowed and not allow_model)
    if not narrowed or not found.ok:
        return found
    chosen, choices, _ = policy
    item = next((item for item in chosen.models if item.id == found.model), None)
    path = Path(root) / 'harnesses' / adapter.name / 'harness.json'
    if (item is None and not allow_model
            or not allow_model and not found.verified and (found.model != model.strip() or found.effort != effort)):
        return replace(found, ok=False, reason=f'Model {model!r} is not allowed by {path}; choose a model from '
                       + names)
    options = choices.get(found.model, {})
    if (not allow_effort and effort is not None and item is not None
            and (found.verified or 'efforts' in options) and effort not in item.efforts):
        return replace(found, ok=False, reason=f'Effort {effort!r} for {item.id} is not allowed by {path}; '
                       f'choose an effort from {", ".join(item.efforts)}')
    if not allow_effort and effort is not None and item is None:
        return replace(found, ok=False, reason=f'Effort {effort!r} for {found.model!r} is not offered by {path}')
    if effort is None and use_default:
        effort = options.get('default_effort')
    if found.verified:
        return replace(found, effort=effort)
    level = f' with effort {effort!r}' if effort is not None else ''
    return replace(found, effort=effort, reason=f"mv2 could not verify model {found.model!r}{level} against its catalog. "
                                 'The harness decides whether it can use this choice.')



def saved_choice(root, adapter, properties, *, model=None, effort=None, operator=False):
    """Choose the next resume's settings without preparing or changing a native session.

    None keeps a recorded field; an empty string clears it. Unrestricted models without effort keep the same
    native acceptance policy as resume. A changed model can drop inherited effort only when unset is allowed.
    """
    from .run_environment import launch
    selected = properties.get('model') if model is None else model or None
    chosen_effort = properties.get('effort') if effort is None else effort or None
    effective = selected or adapter.default_model
    narrowed = restricted(adapter)
    environment = launch(adapter)
    changed = model is not None and not same_model(adapter, properties.get('model') or adapter.default_model,
                                                   effective, environment)
    notices = []
    if effort == '' and properties.get('effort') is not None:
        notices.append(f"Cleared recorded effort {properties['effort']!r}; using the harness default.")

    def admitted(level):
        if level is not None:
            if getattr(adapter, 'supports_launch_effort', False) is not True:
                return ModelCheck(ok=False, reason=f'Harness {adapter.name} does not support --effort for an individual launch')
            if not effective:
                return ModelCheck(ok=False, reason='Give --model with --effort when there is no recorded or configured model')
        if not narrowed and level is None:
            return ModelCheck(ok=True, model=effective)
        return check(root, adapter, effective, effort=level, environment=environment,
                     allow_model=bool(selected) and (operator or model is None),
                     allow_effort=operator and effort is not None or effort is None and not changed)

    checked = admitted(chosen_effort)
    if not checked.ok and changed and effort is None and chosen_effort is not None:
        without = admitted(None)
        if without.ok:
            reason = checked.reason or 'The selected model cannot use it'
            notices.append(f"Dropped recorded effort {chosen_effort!r}. {reason.rstrip('.')}. "
                           'The next launch will use its default effort.')
            chosen_effort, checked = None, without
    if not checked.ok:
        reason = checked.reason or 'The model and effort are not allowed by the harness settings'
        if effort is None and chosen_effort is not None:
            reason += (f"; effort {chosen_effort!r} came from the agent's record. "
                       f"Use mv2 set-model {properties['name']} --effort default to clear it when permitted")
        raise ValueError(reason)
    if narrowed and selected is not None:
        selected = checked.model
    if narrowed and not checked.verified:
        notices.append(checked.reason)
    return selected, chosen_effort, notices


def for_launch(root, harness):
    """Private dashboard projection; public catalog types keep their existing shape."""
    from .. import harnesses
    from .run_environment import launch
    adapter = harnesses.load(root, harness)
    environment = launch(adapter)
    full = _catalog(adapter, environment)
    narrowed = restricted(adapter)
    if narrowed:
        found, choices, unverified = _policy(root, adapter, environment, full)
    elif full is None:
        return None
    else:
        found, choices = full, {}
        unverified = ()
    configured = _check(adapter, adapter.default_model, None, environment) if adapter.default_model else None
    default_model = (configured.model if configured and configured.ok
                     and any(item.id == configured.model for item in found.models) else None)
    unset = not narrowed or default_model is not None
    try:
        operator = operator_choice(root)
    except (OSError, ValueError):
        operator = False  # Unproved identity can still read the offers.
    return {'models': [{**asdict(item), 'effort_unset': True, 'verified': item.id not in unverified,
                        'configured_effort': choices.get(item.id, {}).get('default_effort')}
                       for item in found.models],
            'free_form': found.free_form or operator, 'narrowed': narrowed, 'unset': unset,
            'effort_free_form': operator and getattr(adapter, 'supports_launch_effort', False) is True,
            'default_model': default_model, 'problems': []}


def display_names(root, harness, *, adapter=None):
    """Labels for recorded choices, independent of the allowed subset and native running settings."""
    from .. import harnesses
    from .run_environment import launch
    adapter = harnesses.load(root, harness) if adapter is None else adapter
    environment = launch(adapter)
    names = {}
    try:
        found = _catalog(adapter, environment)
        names.update({key: item.name for item in found.models for key in (item.id, *item.aliases)} if found else {})
        if callable(getattr(adapter, 'model_names', None)):
            names.update(effects.call(adapter, 'model_names', environment=environment))
    except (OSError, ValueError, TypeError, KeyError):
        pass  # Explicit display settings remain usable when table metadata cannot be read.
    def labels(values):
        return {key: value for key, value in values.items() if isinstance(key, str) and isinstance(value, str)
                and value.strip() and not any(char in value for char in ('\0', '\n', '\r'))}

    return labels(names), labels((getattr(adapter, 'settings', None) or {}).get('model_names', {}))


def _display_metadata(root, harness, cache):
    """One table/settings read per scope and harness; display failures never damage an agent row."""
    key = (root, harness)
    if key not in cache:
        try:
            from .. import harnesses
            adapter = harnesses.load(root, harness)
            names, overrides = display_names(root, harness, adapter=adapter)
            default = getattr(adapter, 'default_model', None)
            if not isinstance(default, str) or not default.strip():
                default = None
            cache[key] = names, overrides, default
        except Exception:
            cache[key] = {}, {}, None
    return cache[key]


def model_name(root, properties, model, cache):
    """Labels use the exact override first, then table aliases; unknown spellings stay unlabeled."""
    harness = properties.get('harness')
    if not isinstance(model, str) or not model or not isinstance(harness, str) or not harness:
        return None
    names, overrides, _ = _display_metadata(root, harness, cache)
    return overrides.get(model, names.get(model.strip()))


def recorded_name(root, properties, cache):
    return model_name(root, properties, properties.get('model'), cache)


def default_fields(root, properties, cache):
    """The launch default is separate from requested and observed choices; effort has no default here."""
    harness = properties.get('harness')
    default = _display_metadata(root, harness, cache)[2] if isinstance(harness, str) and harness else None
    return {'default_model': default, 'default_model_name': model_name(root, properties, default, cache)}


def require_command(root, adapter, model, effort, environment, command, **choices):
    """Final preparation and automatic fallback must keep the admitted canonical choice."""
    notice = None
    if not restricted(adapter):
        return []
    for candidate in (command, command.fallback):
        if candidate is None:
            continue
        actual = {**environment, **dict.fromkeys(candidate.unset_env, None), **candidate.environment}
        result = check(root, adapter, model, effort=effort, environment=actual, **choices)
        if result.ok is not True:
            raise ValueError(result.reason or 'The prepared command is outside the model subset')
        if result.model != model:
            raise ValueError('The prepared command changes the resolved model; choose its allowed canonical ID')
        if not result.verified:
            notice = result.reason
    return [notice] if notice else []
