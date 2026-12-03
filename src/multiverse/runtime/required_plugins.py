"""Admission for a prepared command and the runner's selected launch request."""
from collections.abc import Mapping
from dataclasses import replace

from ..errors import LaunchRefused


class Refused(LaunchRefused):
    """A launch does not meet its universe's plugin requirements."""


def _required(root):
    from ..plugins.requirements import required_for

    try:
        names = required_for(root)
    except LaunchRefused as error:
        raise Refused(str(error)) from None
    if names:
        from ..plugins.loader import safe_mode

        if safe_mode():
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
    _check(root, _required(root), request.get('proved_plugins'), request.get('plugins'),
           proof_problems=request.get('plugin_proof_problems'), family=request.get('harness_family'),
           mode=request.get('native_mode'))


def check_retry(root):
    """A startup replacement currently carries no adapter proof of its own."""
    _check(root, _required(root), (), retry=True)
