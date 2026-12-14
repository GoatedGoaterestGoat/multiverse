"""In-memory drafts, edited directly in the hierarchy like the V1 monitor.

A draft is a pending row. It adds itself to a snapshot copy, renders its own
cells, validates what only the dashboard knows, and names the backend
operation that creates it. The dashboard stays unaware of each kind's fields.
"""
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from ..display import clean
from ..universe import slug
from . import theme
from .tree import agent_key, group_key

HINT = theme.OVERLAY1
# A dot-prefixed name can never be a real subverse, so the draft row cannot collide.
PENDING = ".draft"


@dataclass
class Draft:
    scope: Path
    previous_key: str | None
    values: dict
    active: str = "name"
    cursor: int = 0
    select_all: bool = True

    fields = ("name",)
    labels = {"name": "Name"}
    columns = ("name", "summary")
    operation = verb = ""
    saves = "create"  # what Enter does, for the hints
    failed = False  # its operation has just failed

    def arguments(self, values):
        """What the backend operation takes."""
        return self.scope, values

    def describe(self, result):
        """The status line after the operation, or None for the usual one."""
        return None

    def __post_init__(self):
        self.cursor = len(self.values[self.active])

    def label(self):
        return self.labels[self.active]

    def focus(self, name):
        self.active = name
        self.cursor = len(self.values[name])
        self.select_all = True

    def focus_column(self, column):
        """Focus the field shown in a clicked table column."""
        self.focus(column if column in self.fields else "name")

    def insert(self, text):
        if self.select_all:
            self.values[self.active], self.cursor = "", 0
        value = self.values[self.active]
        self.values[self.active] = value[:self.cursor] + text + value[self.cursor:]
        self.cursor += len(text)
        self.select_all = False

    def paste(self, text):
        # Every field is a single line; keep what was meant, not a stray newline.
        lines = text.strip().splitlines()
        self.insert(lines[0] if lines else "")

    def edit(self, event):
        key, value = event.key, self.values[self.active]
        if key in ("tab", "shift+tab"):
            fields = self.fields
            self.focus(fields[(fields.index(self.active) + (-1 if key == "shift+tab" else 1)) % len(fields)])
        elif key in ("left", "right", "home", "end"):
            self.cursor = {"left": max(0, self.cursor - 1), "right": min(len(value), self.cursor + 1),
                           "home": 0, "end": len(value)}[key]
            self.select_all = False
        elif key == "ctrl+a":
            self.select_all = True
        elif key == "ctrl+u":
            self.values[self.active], self.cursor, self.select_all = "", 0, False
        elif key in ("backspace", "delete"):
            if self.select_all:
                self.values[self.active], self.cursor = "", 0
            elif key == "backspace" and self.cursor:
                self.values[self.active] = value[:self.cursor - 1] + value[self.cursor:]
                self.cursor -= 1
            elif key == "delete":
                self.values[self.active] = value[:self.cursor] + value[self.cursor + 1:]
            self.select_all = False
        elif event.character and event.character.isprintable():
            self.insert(event.character)

    def cell(self, name):
        text = Text(clean(self.values[name]) or "default", style=theme.SUBTEXT0)
        if name == self.active:
            if self.select_all:
                text.stylize("reverse")
            else:
                text = Text(clean(self.values[name]) + " ", style=theme.TEXT)
                text.stylize("reverse", self.cursor, self.cursor + 1)
        return text

    def problem(self, values, snapshot):
        """A (field, message) the dashboard can show before calling the backend."""
        return None


class AgentDraft(Draft):
    """Name, harness, model and, where the picked model takes one, effort.

    A harness with a model list (core's, narrowed by the universe's harness settings) offers it as a picker, with
    `default` (leave it unset, for the harness to decide) only where core allows that; where the harness settings
    configure the model that leaves it unset (core's `default_model`), the effort follows that model. The lists show
    only what the settings offer; where core also takes a model or an effort they don't list, from a person, it is
    typed beside them. A harness without a list takes a typed model. The list is read off the event
    loop and kept in `choices`, per harness: absent while it is being read, None when the harness has none."""
    labels = {"name": "Name", "harness": "Harness", "model": "Model", "effort": "Effort"}
    columns = ("name", "harness", "summary")
    operation, verb = "spawn", "Spawn agent"

    def __init__(self, scope, previous_key, values, harnesses=()):
        super().__init__(scope, previous_key, {"model": "", "effort": "", **values})
        self.harnesses = tuple(harnesses)
        self.choices = {}
        self.asking = set()  # harnesses whose list is being read
        self.effort_for = None  # the model the effort was last settled for

    @property
    def fields(self):
        return ("name", "harness", "model", "effort") if self.takes_effort() else ("name", "harness", "model")

    @property
    def key(self):
        return agent_key({"universe": str(self.scope), "id": "__draft__"})

    def listed(self):
        """The chosen harness's model list, or None while it is being read, or when it has none."""
        found = self.choices.get(self.values["harness"])
        return found if isinstance(found, dict) and found.get("models") else None

    def typed(self, field="model"):
        """Whether a model, or an effort, may also be typed beside its list: core takes ones it doesn't list."""
        return bool((self.listed() or {}).get("free_form" if field == "model" else "effort_free_form"))

    def reading(self):
        return self.values["harness"] not in self.choices

    def model(self):
        listed = self.listed()
        return next((m for m in listed["models"] if m["id"] == self.values["model"]), None) if listed else None

    def configured(self):
        """The listed model leaving the model unset launches (core's default_model), whatever is picked now."""
        listed = self.listed()
        wanted = (listed or {}).get("default_model")
        return next((m for m in listed["models"] if m["id"] == wanted), None) if wanted else None

    def effective(self):
        """The listed model the effort follows: the one picked (or typed, by its ID or an alias), or with `default`
        the one the harness settings configure (core's default_model, never the table's), which leaving the model
        unset launches."""
        listed, wanted = self.listed(), self.values["model"].strip()
        if not wanted:
            return self.configured()
        return self.model() or next((m for m in (listed or {}).get("models", ())
                                     if wanted == m["id"] or wanted in (m.get("aliases") or ())), None)

    def efforts(self):
        model = self.effective()
        return tuple(model.get("efforts") or ()) if model else ()

    def takes_effort(self):
        """Whether there is an effort to choose: the model lists some, or one may be typed for a model mv2 can't
        check. A known model that lists none takes none, and core takes no effort without a model."""
        if self.efforts():
            return True
        model = self.effective()
        known = model.get("verified") is not False if model else not self.values["model"].strip()
        return self.typed("effort") and not known

    def unset_allowed(self, field):
        """Whether core lets this field be left to the harness: a narrowed list may not, since the harness's own
        choice could fall outside it."""
        if field == "model":
            return (self.listed() or {}).get("unset", True) is not False
        return (self.effective() or {}).get("effort_unset", True) is not False

    def options(self, field=None):
        """What the picker for `field` (the active one) offers, `""` meaning the harness default; None to type."""
        field = field or self.active
        if field == "harness":
            return self.harnesses
        if field == "model" and (listed := self.listed()):
            ids = tuple(m["id"] for m in listed["models"])
            return ("", *ids) if self.unset_allowed("model") else ids
        if field == "effort" and (efforts := self.efforts()):
            return ("", *efforts) if self.unset_allowed("effort") else efforts
        return None

    def missing(self, values):
        """A (field, message) for a field that can't be left to the harness and has no choice yet."""
        for key in ("model", "effort"):
            if key in self.fields and self.options(key) is not None and not values[key] and not self.unset_allowed(key):
                why = ("name no default one" if self.typed(key) else "allow only those listed")
                return key, (f"Choose{' or type' if self.typed(key) else ''} a{'n' if key == 'effort' else ''} {key}: "
                             f"this harness's settings {why}.")
        return None

    def option_label(self, field, value):
        if not value and not self.unset_allowed(field):
            return f"choose a{'n' if field == 'effort' else ''} {field}"
        if field == "model" and not value and (configured := self.configured()):
            label = self.listed().get("default_label") or configured.get("name") or configured["id"]
            suffix = " · unverified" if configured.get("verified") is False else ""
            return f"default ({clean(label)}{suffix})"
        if field == "effort" and not value and (level := (self.effective() or {}).get("configured_effort")):
            return f"default ({clean(level)})"  # what the harness settings start it with when none is chosen
        if field == "model" and value:
            model = next((m for m in self.listed()["models"] if m["id"] == value), None)
            name = clean(model.get("name") or value) if model else clean(value)
            mark = " · unverified" if model and model.get("verified") is False else ""  # before a long ID wraps
            return name + mark + ("" if name == clean(value) else f" ({clean(value)})")
        return clean(value) or "default"

    def choose(self, field, value):
        self.values[field] = value
        if field == "harness":
            self.values["model"] = self.values["effort"] = ""
        if field == self.active:  # typing next replaces the pick
            self.cursor, self.select_all = len(value), True
        self.settle()

    def settle(self):
        """Keep the model and effort among what the lists now offer, and focus off a field that went away."""
        if ((listed := self.listed()) and not self.typed()
                and self.values["model"] not in {m["id"] for m in listed["models"]}):
            self.values["model"] = ""
        model, efforts = self.values["model"], self.efforts()
        moved, self.effort_for = self.effort_for not in (None, model), model
        # An effort that isn't listed was typed, or saved, for the model it is with: another listed model drops it.
        if not self.takes_effort() or (self.values["effort"] not in efforts
                                       and (not self.typed("effort") or moved and efforts)):
            self.values["effort"] = ""
        if self.active not in self.fields:
            self.focus("model")

    def focus_column(self, column):
        super().focus_column("model" if column == "summary" else column)

    def insert(self, text):
        if self.active == "name" or (self.active in ("model", "effort") and not self.reading()
                                     and (self.options() is None or self.typed(self.active))):
            super().insert(text)
            self.settle()

    def edit(self, event):
        key = event.key
        if key in ("tab", "shift+tab"):
            return super().edit(event)
        if self.active == "model" and self.reading():
            return  # nothing to edit until the harness's list is read
        options = self.options()
        if options is None or (self.active in ("model", "effort") and self.typed(self.active)
                               and key not in ("up", "down")):
            super().edit(event)  # typing, or editing what was typed; ↑↓ still choose from the list
            return self.settle()
        if options and key in ("left", "up", "right", "down", "space", "home", "end"):
            current = self.values[self.active]
            backward = key in ("left", "up")
            # Nothing chosen yet: the first step forward is the first choice, the first step back the last.
            index = options.index(current) if current in options else (len(options) if backward else -1)
            index = (index + (-1 if backward else 1)) % len(options)
            if key in ("home", "end"):
                index = 0 if key == "home" else len(options) - 1
            self.choose(self.active, options[index])

    def cell(self, name):
        if name == "harness":
            return Text(clean(self.values[name]) + " ▾", style="reverse" if name == self.active else theme.SUBTEXT0)
        if name == "model" and self.reading():
            return Text("reading models…", style="reverse" if name == self.active else HINT)
        if self.typing(name):
            return super().cell(name)
        if name in ("model", "effort") and self.options(name) is not None:
            model = self.model() if name == "model" else None
            label = clean(model.get("name") or self.values[name]) if model else self.option_label(name, self.values[name])
            return Text(label + " ▾", style="reverse" if name == self.active else theme.SUBTEXT0)
        return super().cell(name)

    def typing(self, name):
        """Whether this field holds a typed model or effort, or one being typed, so it shows as text, not as a pick."""
        return bool(name in ("model", "effort") and self.typed(name) and self.values[name]
                    and (self.values[name] not in (self.options(name) or ())
                         or (name == self.active and not self.select_all)))

    def column_cell(self, column):
        if column != "summary":
            return self.cell(column)
        text = Text("Model: ", style=HINT) + self.cell("model")
        if self.takes_effort():
            text += Text(" · Effort: ", style=HINT) + self.cell("effort")
        return text

    def add_to(self, snapshot):
        # Harnesses are read from each snapshot so a removed one needs a new choice.
        self.harnesses = tuple(next((g.get("harnesses", []) for g in snapshot["groups"]
                                     if g["path"] == str(self.scope)), []))
        row = {"id": "__draft__", "universe": str(self.scope), "name": self.values["name"],
               "harness": self.values["harness"], "live": "new", "phase": "draft", "status": "—"}
        return {**snapshot, "agents": [*snapshot["agents"], row]}

    def problem(self, values, snapshot):
        for key in ("name", "harness"):
            if not values[key]:
                return key, f"{self.labels[key]} is required."
            if key == "harness" and values[key] not in self.harnesses:
                return key, "Choose a harness configured in this group."
            try:
                slug(values[key])
            except ValueError as error:
                return key, str(error)
            if key == "name" and any(a["name"] == values["name"] and Path(a["universe"]) == self.scope
                                     for a in snapshot["agents"]):
                return key, "That name is already used in this group."
        if self.reading():
            return "model", "Still reading this harness's models; try again in a moment."
        return self.missing(values)

    def created_key(self, agent):
        return agent_key({**agent, "universe": str(self.scope)})


class ModelDraft(AgentDraft):
    """An existing agent's saved model and effort, edited in its own row with the new-agent row's picker; the next
    resume launches with them, and a running session keeps its model until then.

    It starts from the saved choice. A saved spelling the list names by another (an alias such as `opus` for the
    listed ID) is picked as that ID; one the list doesn't offer, such as a model outside the harness's subset,
    leaves nothing picked and says so, so it must be chosen again."""
    columns = ("name", "summary")
    operation, verb, saves = "set_model", "Set model", "save"

    def __init__(self, scope, previous_key, row):
        super().__init__(scope, previous_key, {"name": row["name"], "harness": row["harness"],
                                               "model": row.get("model") or "", "effort": row.get("effort") or ""},
                         (row["harness"],))
        self.row = row
        self.saved = (row.get("model") or "", row.get("effort") or "")
        self.unlisted = None  # a saved model the list doesn't offer
        self.saved_as = self.saved[0]  # the listed ID a saved alias is picked as
        self.active = "model"
        self.focus("model")

    @property
    def fields(self):
        return ("model", "effort") if self.takes_effort() else ("model",)

    @property
    def key(self):
        return agent_key(self.row)

    def settle(self):
        listed = self.listed()
        saved = self.saved[0]
        if listed and saved and self.values["model"] == saved and saved not in {m["id"] for m in listed["models"]}:
            found = next((m["id"] for m in listed["models"] if saved.strip() in (m.get("aliases") or ())), None)
            if found:
                self.values["model"] = self.saved_as = found
            elif not self.typed():
                self.unlisted, self.values["model"] = saved, ""
        super().settle()
        if self.active not in self.fields:
            self.focus("model")

    def choose(self, field, value):
        if field == "model":
            self.unlisted = None
        super().choose(field, value)

    def focus_column(self, _column):
        """A click anywhere in the row picks the model: its name isn't a field here."""
        self.focus("model")

    def insert(self, text):
        if self.active == "model":
            self.unlisted = None
        super().insert(text)

    def option_label(self, field, value):
        if field == "model" and not value and self.unlisted:
            return f"{clean(self.unlisted)}: not allowed here, choose a model"
        return super().option_label(field, value)

    def cell(self, name):
        if name == "name":
            return Text(clean(self.values["name"]), style=theme.TEXT)
        return super().cell(name)

    def add_to(self, snapshot):
        return snapshot  # its row is the agent's own

    def effort(self, values):
        """The effort to save: the one picked, or, where the model takes none or the harness lists none, None, so
        core keeps a saved effort the model still takes, as `resume --model` does, and says when it drops one."""
        return values.get("effort", "") if "effort" in self.fields else None

    untouched = "its model wasn't changed"  # when its agent leaves the list mid-edit

    def unchanged(self, values):
        return f"{clean(values['name'])}'s model and effort are unchanged."

    def changed(self, values):
        effort = self.effort(values)
        same = values["model"] in (self.saved[0], self.saved_as)  # a saved alias, picked as its listed ID
        return not same or (self.saved[1] if effort is None else effort) != self.saved[1]

    def problem(self, values, snapshot):
        if self.reading():
            return "model", "Still reading this harness's models; try again in a moment."
        if self.unlisted and not values["model"]:
            return "model", f"{clean(self.unlisted)} isn't allowed here any more: choose a model."
        return self.missing(values)

    def arguments(self, values):
        return self.scope, self.row["id"], values["model"], self.effort(values)

    def describe(self, result):
        notes = [clean(note) for note in (result or {}).get("notices") or ()]
        return " ".join([f"Saved {clean(self.row['name'])}'s model for its next resume.", *notes]), False

    def created_key(self, _result):
        return self.key


class RenameDraft(Draft):
    """An existing agent's name, edited in its own row (R). Core checks the new name; a refusal keeps the field."""
    labels = {"name": "New name"}
    operation, verb, saves = "rename", "Rename agent", "rename"
    untouched = "it wasn't renamed"  # when its agent leaves the list mid-edit

    def __init__(self, scope, previous_key, row):
        super().__init__(scope, previous_key, {"name": row["name"]})
        self.row = row

    @property
    def key(self):
        return agent_key(self.row)

    def column_cell(self, _column):
        return Text("Rename · Enter renames · Esc cancels", style=HINT)

    def add_to(self, snapshot):
        return snapshot  # its row is the agent's own

    def changed(self, values):
        return values["name"] != self.row["name"]

    def unchanged(self, values):
        return f"{clean(values['name'])} keeps its name."

    def problem(self, values, snapshot):
        return ("name", "Type the new name.") if not values["name"] else None

    def arguments(self, values):
        return self.scope, self.row["id"], values["name"]

    def describe(self, result):
        """What mv2 rename says, in one line: the new name, and what became of the harness's own session name."""
        from ..tools import rename
        return " ".join(rename.describe(result).split("\n")), False

    def created_key(self, _result):
        return self.key


class SubverseDraft(Draft):
    """Name only; the backend validates it and a failure keeps the draft."""
    labels = {"name": "Subverse name"}
    operation, verb = "subverse", "Create subverse"

    @property
    def key(self):
        return group_key(self.scope / "subverses" / PENDING)

    def column_cell(self, _column):
        return Text("New subverse · Enter creates · Esc cancels", style=HINT)

    def add_to(self, snapshot):
        parent = next((g for g in snapshot["groups"] if g["path"] == str(self.scope)), {})
        group = {"path": str(self.scope / "subverses" / PENDING), "parent": str(self.scope),
                 "name": self.values["name"], "description": "", "accent": parent.get("accent", theme.SUBTEXT0),
                 "harnesses": [], "alive": 0, "blocked": 0, "waiting": 0, "total": 0}
        return {**snapshot, "groups": [*snapshot["groups"], group]}

    @staticmethod
    def created_key(path):
        return group_key(path)
