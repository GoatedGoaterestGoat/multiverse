"""Bring src/multiverse/harnesses/claude/models.json up to date with an installed Claude Code.

    python scripts/gen_claude_models.py                # with the claude on PATH
    python scripts/gen_claude_models.py BINARY         # with that Claude Code binary
    python scripts/gen_claude_models.py --check        # exit 1 when the table is stale for that binary
    python scripts/gen_claude_models.py --catalog FILE # with a saved copy of the public catalog

Claude Code has no command that lists its models, and since 2.1.339 its binary holds no readable catalog. So this
updates the committed table from two sources:
- Anthropic's public model catalog, which Claude Code's /model picker shows: names, output limits, the default model, and
  where each model is offered.
- Claude Code itself, started with each ID and alias of the table on each provider and asked what it made of it
  (`initialize` and `get_settings`, in an empty home with a made-up key: no model request, and nothing of the person's is
  read): the model it would run, the efforts that model takes there, and its default effort.
Neither says a model's IDs on other providers or whether it takes the "[1m]" suffix, so those stay as the table has them.
For a model the table lacks, this stops and says what to add by hand. What Claude Code didn't confirm is printed, and
keeps its old value. mv2 itself reads only the table: each Claude Code version check reruns this script and commits it.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "src" / "multiverse" / "harnesses" / "claude" / "models.json"
CATALOG = "https://downloads.claude.ai/model-catalog/v1/catalog.json"
IDS = "https://platform.claude.com/docs/en/models/overview"  # each model's IDs per provider
PROVIDERS = ("first_party", "bedrock", "vertex", "foundry", "anthropic_aws", "anthropic_google_cloud", "mantle",
             "gateway")
# What makes Claude Code use each provider. A gateway comes from its login, so it can't be asked about.
ASKED = {
    "first_party": {},
    "bedrock": {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "us-east-1"},
    "vertex": {"CLAUDE_CODE_USE_VERTEX": "1", "CLOUD_ML_REGION": "global", "ANTHROPIC_VERTEX_PROJECT_ID": "x"},
    "foundry": {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": "x"},
    "anthropic_aws": {"CLAUDE_CODE_USE_ANTHROPIC_AWS": "1", "AWS_REGION": "us-east-1", "ANTHROPIC_AWS_WORKSPACE_ID": "x"},
    "anthropic_google_cloud": {"CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "1", "ANTHROPIC_GOOGLE_CLOUD_PROJECT": "x"},
    "mantle": {"CLAUDE_CODE_USE_MANTLE": "1", "AWS_REGION": "us-east-1"},
}
MADE_UP = "claude-made-up-9"  # shows what Claude Code answers for an ID it doesn't know
LEVELS = ("low", "medium", "high", "xhigh", "max")
SUFFIX = "[1m]"


def shape(ok, what):
    """Fail loudly on a catalog shape this script doesn't know, rather than write a partial table."""
    if not ok:
        raise SystemExit(f"model catalog: {what}; update scripts/gen_claude_models.py for it")


def newer(needed, version):
    return [int(part) for part in needed.split(".")] > [int(part) for part in version.split(".")]


def picker(release, version):
    """From the public catalog, Claude Code's (`cc`) picker: each model it offers to `version`, and the default model."""
    shape(isinstance(release, dict) and release.get("schema_version") == 1,
          f"catalog schema {release.get('schema_version') if isinstance(release, dict) else None!r}")
    cc = (release.get("surfaces") or {}).get("cc")
    shape(isinstance(cc, dict), "a catalog without Claude Code's surface")
    configs, states = cc.get("model_selector_config"), cc.get("model_selector_state")
    shape(isinstance(configs, list) and len(configs) == 1 and isinstance(configs[0], dict)
          and isinstance(configs[0].get("models"), list) and configs[0]["models"], "the catalog's models")
    shape(isinstance(states, list) and len(states) == 1 and isinstance(states[0], dict)
          and isinstance(states[0].get("model"), str), "the catalog's default model")
    offered = {}
    for entry in configs[0]["models"]:
        shape(isinstance(entry, dict) and isinstance(entry.get("id"), str), "a model without an id")
        name, runtime, places = entry["id"], entry.get("runtime"), entry.get("offered_on")
        shape(isinstance(runtime, dict), f"{name}'s runtime")
        needed = entry.get("min_claude_code_version") or "0"
        shape(isinstance(places, list) and set(places) <= set(PROVIDERS), f"{name}'s providers")
        shape(all(isinstance(value, str) and value for value in (entry.get("name"), runtime.get("family"))),
              f"{name}'s name or family")
        shape(all(type(runtime.get(key)) is int and runtime[key] > 0 for key in ("max_input_tokens", "max_output_tokens")),
              f"{name}'s token limits")
        shape(isinstance(needed, str) and re.fullmatch(r"\d+(\.\d+)*", needed), f"{name}'s oldest Claude Code")
        if not newer(needed, version):
            offered[name] = {"name": entry["name"], "family": runtime["family"], "context": runtime["max_input_tokens"],
                             "max_output_tokens": runtime["max_output_tokens"], "picker": sorted(places)}
    return offered, states[0]["model"]


def efforts(reply, name):
    """The efforts Claude Code lists for the model `name` (None when it lists no such model), and whether it knows the
    name: it shows an ID it doesn't know as typed. An ID that has an alias is listed under the alias."""
    rows = reply["models"]
    row = (next((row for row in rows if row["value"] == name), None)
           or next((row for row in rows if row["resolvedModel"].removesuffix(SUFFIX) == name), None))
    if row is None:
        return None, False
    found = list(row.get("supportedEffortLevels") or [])
    shape(set(found) <= set(LEVELS), f"effort levels {found}")
    return found, row["displayName"] != name


def updated(table, release, version, ask):
    """The table for Claude Code `version`, and what it didn't confirm. `ask(provider, name)` gives its answer: the
    `models` it lists, and the `model` and default `effort` it would run `name` with on that `provider`."""
    # The catalog names a model by its first-party ID, which is often dated ("claude-haiku-4-5-20251001").
    names = {name: item["id"] for item in table["models"]
             for name in (item["id"], item["provider_ids"].get("first_party")) if name}
    shown, default = picker(release, version)
    lacking = sorted({*shown, default} - set(names))
    if lacking:
        raise SystemExit(f"models.json lacks {', '.join(lacking)}. Add an entry for each by hand, shaped like the others: its "
                         f"IDs ({IDS}), its context_window, and long_context_window, null unless it takes {SUFFIX}. Then rerun.")
    offered = {names[name]: facts for name, facts in shown.items()}
    asked = [(key, name) for key in ASKED for name in
             (MADE_UP, *table["aliases"], *filter(None, (item["provider_ids"].get(key) for item in table["models"])))]
    with ThreadPoolExecutor(6) as pool:
        replies = dict(zip(asked, pool.map(lambda pair: ask(*pair), asked)))
    for (key, name), reply in replies.items():
        shape(reply.get("models") and reply.get("model"), f"no answer from Claude Code for {name} on {key}")
        shape(reply["provider"].lower() == key.replace("_", ""), f"Claude Code answered for {reply['provider']}, not {key}")
    unsure, models = [], []
    for item in table["models"]:
        facts, default_effort = offered.get(item["id"], {}), item["default_effort"]
        takes = {key: found for key, found in item.get("efforts_on", {}).items() if key not in ASKED}
        for key in ASKED:
            ident = item["provider_ids"].get(key)
            if not ident:
                continue
            takes[key], reply = item.get("efforts_on", {}).get(key, item["efforts"]), replies[key, ident]
            found, known = efforts(reply, ident)
            if reply["model"].removesuffix(SUFFIX) != ident:
                unsure.append(f"{ident} on {key} (it runs {reply['model']})")
                continue
            if not known:
                unsure.append(f"{ident} on {key}")
            # Some of its rules go by the name, also for an ID it doesn't know.
            if known or found is not None and found != efforts(replies[key, MADE_UP], MADE_UP)[0]:
                takes[key] = found
                if key == "first_party":
                    default_effort = reply["effort"]
        usual = takes.get("first_party", item["efforts"])
        shape(default_effort is None or default_effort in usual, f"{item['id']}'s default effort {default_effort!r}")
        shape(not facts or facts["context"] in (item["context_window"], item["long_context_window"]),
              f"{item['id']}'s context, now {facts.get('context')} tokens: correct models.json, or")
        other = {key: found for key, found in takes.items() if found != usual}
        models.append({
            "id": item["id"], "name": facts.get("name") or item["name"], "family": facts.get("family") or item["family"],
            "provider_ids": item["provider_ids"], "efforts": usual,
            **({"efforts_on": other} if other else {}),  # the providers where it takes other efforts
            "default_effort": default_effort, "inputs": item["inputs"], "context_window": item["context_window"],
            # The window with the "[1m]" suffix, only where Claude Code takes the suffix for this model.
            "long_context_window": item["long_context_window"],
            "max_output_tokens": facts.get("max_output_tokens") or item["max_output_tokens"],
            "default": item["id"] == names[default],
            # The providers whose picker lists it; on others it is hidden (older or gated), though --model may take it.
            "picker": facts.get("picker", [])})
    aliases = {}
    for name, alias in table["aliases"].items():
        means = {"first_party": alias["default"], **alias["per_provider"]}
        for key in ASKED:
            served = replies[key, name]["model"].removesuffix(SUFFIX)
            target = next((item["id"] for item in models if item["provider_ids"].get(key) == served), None)
            shape(target, f"{name} means {served} on {key}, which models.json lacks: add its ID there, or")
            means[key] = target
        usual = means.pop("first_party")
        aliases[name] = {"default": usual, "per_provider": {
            key: target for key, target in means.items() if target != usual or key in alias["per_provider"]}}
    return {"schema": 1, "claude_code": version, "models": models, "aliases": aliases}, unsure


def asking(binary):
    """`ask` for this Claude Code binary, each time in an empty home with only these variables set."""
    asks = "".join(json.dumps({"type": "control_request", "request_id": what, "request": {"subtype": what}}) + "\n"
                   for what in ("initialize", "get_settings"))

    def ask(key, name):
        with tempfile.TemporaryDirectory() as home:
            environment = {var: os.environ[var] for var in ("PATH", "TMPDIR", "LANG", "USER") if var in os.environ}
            environment.update(HOME=home, CLAUDE_CONFIG_DIR=home + "/.claude", ANTHROPIC_API_KEY="x", DISABLE_AUTOUPDATER="1",
                               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", **ASKED[key])
            reply = subprocess.run(
                [binary, "-p", "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "", "--verbose",
                 "--input-format", "stream-json", "--output-format", "stream-json", "--model", name],
                input=asks, cwd=home, env=environment, capture_output=True, text=True, timeout=90)
        found = {}
        for message in map(json.loads, reply.stdout.splitlines()):
            if message.get("type") == "control_response":
                found[message["response"].get("request_id")] = message["response"].get("response") or {}
        applied = found.get("get_settings", {}).get("applied") or {}
        return {"models": found.get("initialize", {}).get("models"), "model": applied.get("model"),
                "effort": applied.get("effort"), "provider": applied.get("apiProvider") or ""}
    return ask


def binary_version(binary):
    found = re.fullmatch(r"\d+\.\d+\.\d+", Path(binary).name)
    if found:  # Claude's installer names each version's binary after it
        return found.group(0)
    output = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    found = re.search(r"\d+\.\d+\.\d+", output.stdout)
    if not found:
        raise SystemExit(f"{binary} --version printed no version")
    return found.group(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("binary", nargs="?", help="a Claude Code binary (default: the claude on PATH)")
    parser.add_argument("--catalog", metavar="FILE", help=f"a saved copy of {CATALOG}")
    parser.add_argument("--check", action="store_true", help="exit 1 when models.json differs")
    args = parser.parse_args()
    binary = args.binary or shutil.which("claude")
    if not binary:
        raise SystemExit("no claude on PATH: name a Claude Code binary")
    binary = os.path.realpath(binary)
    if args.catalog:
        release = json.loads(Path(args.catalog).read_text())
    else:
        with urlopen(CATALOG, timeout=30) as reply:
            release = json.load(reply)
    old = TARGET.read_text()
    table, unsure = updated(json.loads(old), release, binary_version(binary), asking(binary))
    text = json.dumps(table, indent=2) + "\n"
    print(f"public catalog {release.get('version')}; Claude Code {table['claude_code']} did not confirm: {', '.join(unsure) or 'nothing'}")
    if args.check:
        if text != old:
            sys.stdout.writelines(difflib.unified_diff(old.splitlines(True), text.splitlines(True),
                                                       "models.json", "regenerated"))
            return 1
        print("models.json matches", binary)
        return 0
    TARGET.write_text(text)
    print(f"wrote {TARGET.relative_to(ROOT)} from Claude Code {table['claude_code']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
