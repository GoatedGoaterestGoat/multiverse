"""In-memory universe for exploring and testing the real UI without processes."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock

from multiverse.ui import theme
from multiverse.ui.views import DEFAULT_COLUMNS
from multiverse.ui.tree import counts, within
from multiverse.store import uid
from multiverse.universe import focus, slug


class DemoBackend:
    demo = True
    root = Path("/demo/fastvideo/.multiverse")

    def __init__(self):
        self.lock = RLock()
        self.scopes, self.agents, self.messages = {}, [], []
        review, cad = self.root / "subverses/pr-review", self.root / "subverses/cad-lab"
        verify = cad / "subverses/verification"
        for path, title, description, color in (
            (self.root, "Fastvideo", "Video generation · kernels, training and delivery", theme.ACCENTS[0]),
            (review, "PR Review", "Changes, evidence and a clean handoff", theme.ACCENTS[1]),
            (cad, "CAD Lab", "Design trials and harness evaluation", theme.ACCENTS[2]),
            (verify, "Verification", "Reproduce results before promoting a harness", theme.ACCENTS[3]),
        ):
            self.scopes[path] = {"name": title, "description": description, "accent": color, "harnesses": ["codex", "claude", "pi"]}
        samples = [
            (self.root, "secondbrain", "alive", "idle", "working", "Waiting for the kernel benchmark results"),
            (self.root, "kernel-worker", "alive", "working", "working", "Compare fused attention kernels on the reference inputs"),
            (self.root, "training-check", "stopped", "-", "done", "Regression suite passed; evidence is ready for review"),
            (review, "reviewer", "alive", "working", "working", "Trace the changed call sites and verify findings"),
            (review, "pr-writer", "alive", "waiting", "blocked", "Waiting for benchmark evidence before drafting the PR"),
            (cad, "harness-builder", "alive", "working", "working", "Validate the new constraint solver adapter"),
            (verify, "verifier", "stopped", "-", "done", "Reproduced the gearbox trial across three seeds"),
        ]
        for index, (path, name, live, status, phase, summary) in enumerate(samples):
            self.agents.append({"id": f"00000000-0000-4000-8000-{index + 1:012d}", "name": name,
                                "universe": str(path), "harness": "codex" if index % 2 == 0 else "claude", "live": live, "status": status,
                                "phase": phase, "summary": summary, "task": summary, "runtime": {}})
        self.answers = []
        writer = next(agent["id"] for agent in self.agents if agent["name"] == "pr-writer")
        self.prompts = {writer: [{
            "id": "demo-permission", "kind": "permission", "tool": "Bash", "summary": "git push origin draft-pr",
            "detail": {"command": "git push origin draft-pr", "description": "Publish the draft branch"},
            "display": {"title": "Run a command", "subject": "git push origin draft-pr",
                        "lines": ["Publish the draft branch"]},
            "asked_at": None, "answerable": True, "reason": None, "subagent": None, "questions": [],
            "choices": [{"id": "allow", "label": "Yes", "saves_rule": False, "takes_message": False,
                         "meaning": "allow", "short": "Allow once"},
                        {"id": "allow_always", "label": "Yes, and don't ask again for git push", "saves_rule": True,
                         "takes_message": False, "meaning": "allow_always", "short": "Allow always"},
                        {"id": "deny", "label": "No, and tell it what to do instead", "saves_rule": False,
                         "takes_message": True, "meaning": "deny", "short": "Deny"}]}]}

    def snapshot(self, root):
        with self.lock:
            meta = self.scopes[root]
            members = [a for a in self.agents if within(a, root)]
            groups = [{**self.scopes[p], "path": str(p), "parent": str(p.parent.parent) if p != root else None,
                      **counts([a for a in members if within(a, p)])}
                      for p in self.scopes if p.is_relative_to(root)]
            fields = DEFAULT_COLUMNS if root == self.root else ["name", "live", "phase", "summary"]
            return deepcopy({**meta, "root": root, "groups": groups, "counts": counts(members),
                             "columns": fields, "agents": members})

    def find(self, root, reference):
        return next(a for a in self.agents if a["id"] == reference and Path(a["universe"]) == root)

    def spawn(self, root, values, confirmation=None):
        with self.lock:
            row = {"id": uid(), "name": values["name"], "universe": str(root), "harness": values.get("harness", "codex"),
                   "live": "alive", "status": "idle", "phase": "starting", "summary": values.get("task", ""),
                   "task": values.get("task", ""), "model": values.get("model") or None,
                   "effort": values.get("effort") or None, "runtime": {}}
            self.agents.append(row)
            return deepcopy(row)

    def model_choices(self, root, harness):
        """Claude's list here; the other demo harnesses take a typed model."""
        if harness != "claude":
            return None
        return {"models": [{"id": "claude-opus-5-5", "name": "Opus 5.5", "efforts": ["low", "medium", "high", "xhigh"],
                            "aliases": ["opus"], "default": True, "effort_unset": True},
                           {"id": "claude-haiku-4-5", "name": "Haiku 4.5", "efforts": [], "default": False,
                            "effort_unset": True}],
                "free_form": False, "effort_free_form": False, "narrowed": False, "unset": True,
                "default_model": None, "problems": []}

    def set_model(self, root, reference, model, effort):
        """The saved model and effort for the next resume; None keeps the saved effort, as core does."""
        with self.lock:
            agent = self.find(root, reference)
            agent["model"] = model or None
            if effort is not None:
                agent["effort"] = effort or None
            notices = (["Its session keeps its current model until it's stopped and resumed."]
                       if agent["live"] == "alive" else [])
            return {"ok": True, "id": agent["id"], "name": agent["name"], "model": agent["model"],
                    "effort": agent.get("effort"), "notices": notices}

    def rename(self, root, reference, name):
        """As mv2 rename does: a taken or ID-shaped name is refused; a stopped agent's session follows at resume."""
        with self.lock:
            agent = self.find(root, reference)
            taken = {other["name"] for other in self.agents
                     if other["universe"] == agent["universe"] and other is not agent}
            if name in taken:
                raise ValueError(f"{name} is taken in this universe: choose another name")
            previous, agent["name"] = agent["name"], name
            return {"ok": True, "id": agent["id"], "name": name, "previous": previous,
                    "session_name": "renamed" if agent["live"] == "alive" else "next_resume", "notices": []}

    def send(self, root, reference, text, delivery="steer", queue_only=False):
        with self.lock:
            agent = self.find(root, reference)
            delivery = "inbox-only" if queue_only else delivery
            # The demo sends as the person, and a focus holds only agents' messages, so nothing here is held.
            self.messages.append({"id": uid(), "to": reference, "universe": str(root), "text": text,
                                  "delivery": delivery, "at": datetime.now(timezone.utc).isoformat(),
                                  "from": {"name": "user"}})
            return {"delivery": delivery, "state": "queued", "saved": True}

    def focus(self, root, reference, duration=None, turn=False):
        with self.lock:
            agent = self.find(root, reference)
            stamp = datetime.now(timezone.utc)
            until = stamp + timedelta(seconds=focus.seconds(duration)) if duration else None
            agent["focus"] = {"since": stamp.isoformat(), "until": until.isoformat() if until else None,
                              "turns": 1 if turn else None, "by": "user"}
            return {"agent": agent["name"], "focused": True, "ends": focus.ends(agent["focus"]), **agent["focus"]}

    def unfocus(self, root, reference):
        with self.lock:
            agent = self.find(root, reference)
            held = agent.pop("focus", None)
            return {"agent": agent["name"], "focused": False, "was_focused": held is not None,
                    "unread": 0, "unread_while_focused": 0}

    def stop(self, root, reference):
        return self.kill(root, reference)

    def kill(self, root, reference):
        with self.lock:
            self.find(root, reference).update(live="dormant", status="-")

    def resume(self, root, reference, confirmation=None):
        with self.lock:
            self.find(root, reference).update(live="alive", status="idle")

    def inspect(self, root, reference):
        with self.lock:
            agent = self.find(root, reference)
            return f'{agent["harness"]} / {agent["name"]}\n\n{agent["summary"]}\n\n✓ Context loaded\n✓ Workspace inspected\n→ Preparing the next step\n\n[Demo terminal output]'

    def waiting_prompts(self, root, reference):
        """The prompts a demo agent can be answered on, in core's listing shape: while it works, only those that
        don't require waiting (Codex's async questions); every other prompt needs the agent waiting."""
        with self.lock:
            agent = self.find(root, reference)
            prompts = [item for item in deepcopy(self.prompts.get(reference, []))
                       if agent.get("status") == "waiting" or item.get("requires_waiting", True) is False]
            return {"state": "ok", "coverage": "complete", "reason": None, "prompts": prompts}

    def answer_prompt(self, root, reference, prompt_id, values):
        """Take the answer as the harness would: the prompt closes, and with none left the agent goes back to work."""
        with self.lock:
            agent, waiting = self.find(root, reference), self.prompts.get(reference, [])
            item = next((item for item in waiting if item["id"] == prompt_id), None)
            if item is None or (agent.get("status") != "waiting" and item.get("requires_waiting", True) is not False):
                return {"id": prompt_id, "state": "refused", "reason": "The agent isn't waiting on that prompt.",
                        "cause": "not_waiting", "saved_rule": False, "person_answer": None}
            self.answers.append((reference, prompt_id, deepcopy(values)))
            self.prompts[reference] = [item for item in waiting if item["id"] != prompt_id]
            if not self.prompts[reference] and agent.get("status") == "waiting":
                agent["status"] = "working"
            return {"id": prompt_id, "state": "answered", "reason": None, "cause": None, "saved_rule": False,
                    "person_answer": None}

    def unread(self, root, reference):
        """Messages sent inbox-only to the agent; the demo's agents never read them."""
        with self.lock:
            return [{key: message[key] for key in ("at", "from", "text", "delivery")} for message in self.messages
                    if message["to"] == reference and message["delivery"] == "inbox-only"]

    def live_pane(self, root, reference, harness):
        return self.inspect(root, reference)

    # Moves and removals are unchecked here; the real rules live in multiverse.universe.relocate.
    def move_agent(self, root, reference, destination):
        with self.lock:
            agent = self.find(root, reference)
            agent["universe"] = str(destination)
            return deepcopy(agent)

    def move_subverse(self, path, destination):
        with self.lock:
            target = destination / "subverses" / path.name
            self.scopes = {target / p.relative_to(path) if p.is_relative_to(path) else p: meta
                           for p, meta in self.scopes.items()}
            for agent in self.agents:
                if within(agent, path):
                    agent["universe"] = str(target / Path(agent["universe"]).relative_to(path))
            return {"universe": str(target)}

    def remove_agent(self, root, reference):
        with self.lock:
            self.agents.remove(self.find(root, reference))

    def remove_subverse(self, path):
        with self.lock:
            self.agents = [a for a in self.agents if not within(a, path)]
            self.scopes = {p: meta for p, meta in self.scopes.items() if not p.is_relative_to(path)}

    def subverse(self, root, values):
        with self.lock:
            name = slug(values["name"])
            path = root / "subverses" / name
            if path in self.scopes:
                raise ValueError("That subverse already exists")
            self.scopes[path] = {"name": name, "description": "A new demo universe", "accent": theme.ACCENTS[len(self.scopes) % len(theme.ACCENTS)],
                                 "harnesses": ["codex", "claude", "pi"]}
            return path


if __name__ == "__main__":
    from multiverse.ui.app import start

    backend = DemoBackend()
    start(backend.root, backend)
