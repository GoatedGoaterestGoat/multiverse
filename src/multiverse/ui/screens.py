"""Modal screens: button-free forms, full details, and the keyboard help text."""
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, Label, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from ..display import clean
from ..universe import slug

KEYS = """NAVIGATION
↑ / k, ↓ / j   Select a row
← / h          Fold a group, or go to its parent
→ / l          Expand a group, or select its first child
Space          Fold / expand the selected group
Enter          Enter a subverse; attach to a live agent
Backspace      Return to the previous universe, restoring its context
Tab            Move between hierarchy, local view and artifact links
/              Search every subverse, including folded groups
Esc            Clear search, cancel a move, or close the current dialog

AGENTS & GROUPS
n              New agent in the selected group
m              Message the selected agent
f              Focus the selected agent (5 min, 20 min, 1 hour, its next turn or
               until unfocused), or unfocus it. While it is focused (◉), other
               agents' steer and follow-up messages wait in its inbox
K / s          Kill (with confirmation); s is an alias
r              Resume a stopped or dormant agent
e              The selected agent's model and effort for its next resume; Tab field, Enter save, Esc cancel
R              Rename the selected agent in its row; Enter renames, Esc cancels
H              Show / hide retired agents (hidden each time the dashboard opens)
v              Full agent details or group configuration
i              The selected agent's unread inbox messages; they stay unread for it
a              Answer the prompt a waiting agent is stopped at: a permission, a question, a plan
p              Show / hide the inspector (opens only with this key)
P              Plugins of the selected group: on / off here, what each adds, and its settings
C              Columns: turn the agent list's columns on or off and order them; Enter saves, Esc discards
g              New subverse inside the selected group (inline, name only)
x              Move the selected agent or subverse: choose a group, then Enter or x
d              Delete the selected agent or subverse (to trash, with confirmation)
F5             Refresh
q              Quit the dashboard; agents keep running

FORMS
Tab / Shift-Tab  Move between fields
Ctrl+Enter       Submit
Esc              Cancel

INLINE NEW AGENT
n                Add a draft row in the selected group
Tab / Shift-Tab  Name → harness → model → effort (where the model takes one)
↑ / ↓           Choose a harness, model or effort from its list; Enter creates the agent
Enter            Create; Esc discards the draft

MOUSE
Click a group to fold / expand; double-click to enter it.
Click the breadcrumb to return to the previous universe.
Double-click an agent to attach. Scroll the list normally.
The key hints along the bottom are clickable.

Ctrl-b d detaches from an attached agent and returns to the dashboard that
opened it, including when that dashboard runs inside tmux. The dashboard and
agent keep running. On the dashboard itself, Ctrl-b d detaches normally.
These are the default tmux keys; custom prefixes and bindings are preserved.
Ctrl-b L is tmux's stock last-session action, not the dashboard return key."""


class Form(ModalScreen[dict | None]):
    """Button-free forms; cancellation never dispatches an action."""
    BINDINGS = [Binding("escape", "cancel", "Cancel"), Binding("ctrl+enter", "submit", "Submit")]

    def __init__(self, title, fields=(), description=""):
        super().__init__()
        self.form_title, self.fields, self.description = title, fields, description

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.form_title, id="dialog-title", markup=False)
            if self.description:
                yield Static(self.description, id="dialog-description", markup=False)
            with VerticalScroll(id="form-fields"):
                for key, label, default, multiline, required in self.fields:
                    yield Label(label + (" *" if required else ""), markup=False)
                    if multiline:
                        yield TextArea(default, id=f"field-{key}", classes="multiline", soft_wrap=True)
                    else:
                        yield Input(value=default, id=f"field-{key}")
            yield Static("", id="form-error", markup=False)
        yield Footer()

    def on_mount(self):
        if self.fields:
            self.query_one(f"#field-{self.fields[0][0]}").focus()

    def action_cancel(self):
        self.dismiss(None)

    def action_submit(self):
        values = {}
        for key, label, _default, multiline, required in self.fields:
            widget = self.query_one(f"#field-{key}")
            value = (widget.text if multiline else widget.value).strip()
            if required and not value:
                self.query_one("#form-error", Static).update(f"{label} is required.")
                widget.focus()
                return
            if key in ("name", "harness") and value:
                try:
                    slug(value)
                except ValueError as error:
                    self.query_one("#form-error", Static).update(str(error))
                    widget.focus()
                    return
            values[key] = value
        self.dismiss(values)


class ChoiceScreen(ModalScreen[str | None]):
    """Pick one of `options`, given as (key, label) pairs: Enter chooses, Esc cancels.

    Not `Choice`: that is the settings selector widget, and app.tcss styles screens by type. A long description
    scrolls (PgUp / PgDn) above the choices, which always stay in view."""
    BINDINGS = [Binding("escape", "cancel", "Cancel"),  # over the choices' own paging: they are a few lines
                Binding("pageup", "scroll(-1)", "Scroll up", show=False, priority=True),
                Binding("pagedown", "scroll(1)", "Scroll down", show=False, priority=True)]

    def __init__(self, title, options, description=""):
        super().__init__()
        self.choice_title, self.options, self.description = title, options, description

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.choice_title, id="dialog-title", markup=False)
            if self.description:
                with VerticalScroll(id="dialog-about"):
                    yield Static(self.description, id="dialog-description", markup=False)
            yield OptionList(*(Option(label, id=key) for key, label in self.options), id="choices")
        yield Footer()

    def on_mount(self):
        choices = self.query_one("#choices", OptionList)
        choices.highlighted = 0
        choices.focus()

    def on_option_list_option_selected(self, event):
        event.stop()
        self.dismiss(event.option.id)

    def action_scroll(self, direction):
        """Page a description too long to show whole; otherwise the choices, as PgUp / PgDn do in any list."""
        about = next(iter(self.query("#dialog-about")), None)
        if about is not None and about.max_scroll_y > 0:
            (about.scroll_page_down if direction > 0 else about.scroll_page_up)(animate=False)
            return
        choices = self.query_one("#choices", OptionList)
        (choices.action_page_down if direction > 0 else choices.action_page_up)()

    def action_cancel(self):
        self.dismiss(None)


class Details(ModalScreen):
    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, title, content):
        super().__init__()
        self.detail_title, self.content = title, content

    def compose(self):
        with Vertical(id="details-dialog"):
            yield Label(clean(self.detail_title), classes="detail-title", markup=False)
            with VerticalScroll(id="full-details"):
                yield Static(self.content, markup=False)
        yield Footer()

    def action_close(self):
        self.dismiss()


class Refusal(Details):
    """A failure, or notices, too long for a toast, whole and scrollable; Enter or Esc closes it."""
    BINDINGS = [Binding("escape", "close", "Close"), Binding("enter", "close", "Close")]
