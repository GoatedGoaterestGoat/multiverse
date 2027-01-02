"""mv2 update's parser of `plugins migrate --json` as main 565cb18c ships it (tools/update.py, copied unchanged):
the updater that runs the first update to a newer mv2. A new key in that JSON must pass through it."""
import json
from pathlib import Path


def _conversion(target, converted):
    """Classify conversions and missing-plugin notices from `plugins migrate --json`. Raises on a
    record that is not what that command prints."""
    record = json.loads(converted.stdout)
    planned, applied = record["planned"], record["applied"]
    missing = record.get("not_installed", [])
    for name, items in (("planned", planned), ("applied", applied), ("not_installed", missing)):
        if not isinstance(items, list) or not all(isinstance(item, dict) and isinstance(item.get("plugin"), str)
                                                  for item in items):
            raise ValueError(f"{name} must list objects naming their plugin")
    lines = []
    for item in applied:
        where = _scope_label(target, item.get("universe"))
        lines.append(f"{item['plugin']}{where}: converted {Path(str(item['from'])).name} to "
                     f"{Path(str(item['to'])).name}" + (f"; but {item['warning']}" if item.get("warning") else ""))
    failures = [item for item in planned if item.get("problem")]
    for item in failures:
        where = _scope_label(target, item.get("universe"))
        lines.append(f"{item['plugin']}{where}: not converted: {item['problem']}")
    for item in missing:
        name, legacy = item["plugin"], item["file"]
        if not isinstance(legacy, str) or not legacy:
            raise ValueError("not_installed must name its legacy settings file")
        where = _scope_label(target, item.get("universe"))
        # This process can still hold the old plugins module after the code update. Do not call a helper
        # added only in the new code; consume the subprocess's data without loading or probing plugins.
        lines.append(f"{legacy} is here but the {name} plugin isn't installed{where}: "
                     f"run mv2 plugins install {name}, or move {legacy} away to stop using its settings")
    if (converted.returncode or record.get("ok") is False) and not failures:
        # It says it failed without naming what: never "nothing to do".
        detail = " ".join(converted.stderr.split())[:300] or f"exit code {converted.returncode}"
        lines.append(f"the conversion did not finish: {detail}")
        failures = [None]
    state = ("partial" if applied and (failures or missing) else "converted" if applied
             else "failed" if failures else "not_installed" if missing else "none")
    host = record.get("host")
    # The new code's plugins whose act doesn't cover answering prompts until a person allows it (1.25).
    answering = record.get("answering")
    answering = [line for line in answering if isinstance(line, str)] if isinstance(answering, list) else []
    return {"state": state, "universe": str(target), "lines": lines, "answering": answering,
            **({"host": host} if isinstance(host, dict) and isinstance(host.get("state"), str) else {})}


def _scope_label(target, scope):
    if not scope or Path(scope) == Path(target):
        return ""
    try:
        return " in " + "/".join(part for part in Path(scope).relative_to(target).parts if part != "subverses")
    except ValueError:
        return f" in {scope}"
