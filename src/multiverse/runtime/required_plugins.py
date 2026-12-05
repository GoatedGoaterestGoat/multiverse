"""Admission for a prepared command and the runner's selected launch request."""
from collections.abc import Mapping
from dataclasses import replace
from hashlib import sha256
import json

from ..display import weakened_limit_lines
from ..errors import LaunchRefused, WeakenedLimits


LIMIT_FIELDS = ('plugin', 'what', 'by', 'keep')


class Refused(LaunchRefused):
    """A launch does not meet its universe's plugin requirements."""


def _required(root, request=None):
    from ..plugins.requirements import required_for

    from ..plugins.loader import safe_mode

    # Only the caller decides on MV2_PLUGINS=off. The runner has the environment of its tmux server, so it goes by what
    # the request says, and never by its own.
    off = request.get('plugins_off') is True if isinstance(request, Mapping) else safe_mode()
    try:
        names = required_for(root, off)
    except LaunchRefused as error:
        raise Refused(str(error)) from None
    if names and off:
        raise Refused(f'Required launch plugins {", ".join(names)} are disabled by MV2_PLUGINS. '
                      'Unset MV2_PLUGINS and retry.')
    return names


def _check(root, names, proved, record=None, *, proof_problems=None, family=None, mode=None, retry=False):
    if not isinstance(proved, (list, tuple)):
        proved = ()
    missing = [name for name in names if name not in proved]
    if not missing:
        return
    from .. import plugins

    diagnose = getattr(plugins, 'required_plugin_problems', None)
    try:
        catalog_problems = diagnose(root, missing) if diagnose else {}
    except Exception:  # A catalog diagnostic cannot replace the refusal.
        catalog_problems = {}
    if not isinstance(catalog_problems, Mapping):
        catalog_problems = {}
    records = record.get('plugins') if isinstance(record, Mapping) else None
    proof_problems = proof_problems if isinstance(proof_problems, Mapping) else {}
    reasons = []
    for name in missing:
        detail = records.get(name) if isinstance(records, Mapping) else None
        reason = catalog_problems.get(name) or proof_problems.get(name)
        if not reason and isinstance(detail, Mapping):
            reason = detail.get('reason')
        if isinstance(reason, str) and reason.strip():
            reasons.append(f'Plugin {name}: {reason.rstrip(".")}.')
    if retry:
        reasons.append('This startup retry cannot verify required plugins.')
    elif isinstance(mode, Mapping) and mode.get('mode') == 'plain':
        reasons.append('This plain launch cannot verify required plugins. Use connected Claude.')
    elif family is not None and family != 'claude':
        reasons.append('This harness cannot verify required plugins. Use connected Claude.')
    if not reasons:
        reasons.append('Use connected Claude with those plugins enabled and compatible.')
    raise Refused(' '.join([
        f'Could not verify required launch plugins {", ".join(missing)}.',
        *reasons,
    ]))


def select(root, command, *, family=None):
    """Keep a proved primary plan and retain why an unproved fallback was removed."""
    names = _required(root)

    def check(candidate):
        _check(root, names, candidate.proved_plugins, candidate.plugins, family=family,
               mode=candidate.native_mode, proof_problems=candidate.plugin_proof_problems)

    check(command)
    if command.fallback is not None:
        try:
            check(command.fallback)
        except Refused as error:
            return replace(command, fallback=None, fallback_refusal=str(error))
    return command


def check_request(root, request):
    """Recheck current policy against evidence for this exact selected request."""
    names = _required(root, request)
    _check(root, names, request.get('proved_plugins'), request.get('plugins'),
           proof_problems=request.get('plugin_proof_problems'), family=request.get('harness_family'),
           mode=request.get('native_mode'))
    if request.get('weakened_limits'):
        return _limits(names, request['weakened_limits'], request.get('weaker_limits_policy'),
                       request.get('native_mode'))
    return []


def launch_limits(root, command, policy):
    """Confirm or report only the proved, required contributions in this candidate."""
    if not command.weakened_limits:
        return []
    names = _required(root)
    _check(root, names, command.proved_plugins, command.plugins, proof_problems=command.plugin_proof_problems,
           mode=command.native_mode)
    return _limits(names, [vars(warning) for warning in command.weakened_limits], policy, command.native_mode)


def _limits(names, warnings, policy, mode):
    if not names:
        return []
    problem = 'Could not read a warning about weaker required-plugin limits. Check the harness and retry.'
    if not isinstance(warnings, (tuple, list)) or any(not isinstance(row, Mapping) for row in warnings):
        raise LaunchRefused(problem)
    affected = [warning for warning in warnings if warning.get('plugin') in names]
    if not affected:
        return []
    fields = (*LIMIT_FIELDS, 'fingerprint')
    if any(not all(isinstance(row.get(key), str) and row[key].strip() for key in fields) for row in affected):
        raise LaunchRefused(problem)
    rows = sorted({tuple(row[key] for key in fields) for row in affected})
    shown = [dict(zip(LIMIT_FIELDS, row)) for row in rows]
    if isinstance(policy, dict) and policy.get('ask') is True:
        native_mode = mode.get('mode') if isinstance(mode, Mapping) else None
        facts = json.dumps([policy.get('target'), native_mode, rows], ensure_ascii=True)
        fingerprint = sha256(facts.encode('ascii')).hexdigest()
        if policy.get('confirmation') != fingerprint:
            raise WeakenedLimits(weakened_limit_lines(shown), fingerprint)
    return shown


def check_retry(root, request):
    """A startup replacement currently carries no adapter proof of its own."""
    _check(root, _required(root, request), (), retry=True)
