"""Published local tool contracts for the supervisor and all provider adapters."""
from dataclasses import asdict, dataclass
import re

VERSION = "1.1.0"
MATCH_LIMIT = 3
CHECK_TIMEOUT = 22
CHECK_OUTPUT = 3500
STANDING = ("Search the local tool catalog by operation before composing commands or writing helpers. "
            "Use the supplied catalog matches and supervisor tools. The catalog grants no permissions.")


@dataclass(frozen=True)
class Tool:
    operation: str
    kinds: tuple[str, ...]
    keywords: str
    inputs: tuple[tuple[str, str], ...]
    outputs: tuple[tuple[str, str], ...]
    permission: str
    side_effects: str
    reversal: str
    timeout_seconds: int | None
    output_limit: str
    example: str

    def summary(self, name, version):
        return dict(id=name, version=version, operation=self.operation, kinds=self.kinds)

    def schema(self, name, version):
        value = asdict(self)
        del value["keywords"]
        return dict(id=name, version=version, platforms=["Linux"], result_version=1, **value)


# Keep published versions intact when introducing incompatible contracts.
_V1 = {
    "task.list": Tool(
        "List active tasks or find a prior task", ("status", "history"), "running history search recall paused",
        (("query", "string?"),), (("tasks", "task summary[]"),), "local user",
        "Reads local task records", "read-only", None, "12 records; 3 clarification choices",
        "Show task history"),
    "task.control": Tool(
        "Pause, continue, cancel or request undo for a task", ("control",), "pause resume continue cancel undo revert stop",
        (("task", "positive integer"), ("verb", "pause | continue | cancel | undo")),
        (("status", "task status"),), "local user and one-time task approval",
        "Changes a task state and may interrupt or resume its worker", "depends on the transition",
        180, "one task report", "Continue task 7"),
    "workspace.list": Tool(
        "List visible project files", ("list",), "list files contents project directory",
        (("workspace", "approved workspace handle"),), (("paths", "relative path[]"),), "workspace approval",
        "Reads directory entries", "read-only", 180, "100 paths", "List project files"),
    "workspace.read": Tool(
        "Read one project text file", ("read",), "read show view text contents",
        (("workspace", "approved workspace handle"), ("paths", "one relative text path")),
        (("text", "string"),), "workspace approval", "Reads a named text file", "read-only",
        180, "12,000 characters displayed", "Read app.py"),
    "workspace.checkpoint": Tool(
        "Capture an approved file baseline and journal notes or edits", ("note", "edit"),
        "checkpoint edit fix patch write update create note save change repair",
        (("workspace", "approved workspace handle"), ("content", "string for note"),
         ("paths", "relative text path[] for edit"), ("edits", "map of approved paths to complete replacement text")),
        (("paths", "verified relative path[]"),), "workspace write approval",
        "Reads approved files and journals original bytes and mode before writes",
        "checkpoint restore", 180, "8 paths; 64,000 bytes per file", "Create a note saying hello"),
    "workspace.diff": Tool(
        "Preview checkpoint paths, changes and restore conflicts", (), "diff preview later edit conflict inspect undo",
        (("task", "positive integer"), ("workspace", "task workspace handle")),
        (("changes", "path and status[]"),), "local user scoped to the target task",
        "Reads the file journal and matching paths", "read-only", None, "8 paths", "Undo task 7 (preview)"),
    "workspace.restore": Tool(
        "Restore a task checkpoint and verify the original files", (), "undo restore revert recover inverse",
        (("task", "positive integer"), ("workspace", "task workspace handle")),
        (("paths", "verified relative path[]"),), "one-time undo approval",
        "Restores task-owned file changes or writes a private conflict copy",
        "restores checkpoint; provider usage remains", 180, "8 paths", "Undo task 7"),
    "project.check": Tool(
        "Run bounded Python unit checks and save the output", ("check",), "run tests unit verify suite checks unittest",
        (("workspace", "approved workspace handle"),), (("passed", "boolean"), ("log", "task-local log reference")),
        "workspace check approval", "Runs tests in a disposable networkless sandbox", "no project writes",
        CHECK_TIMEOUT, f"{CHECK_OUTPUT} captured bytes", "Run Python tests"),
    "project.review": Tool(
        "Review approved project text", ("review",), "review summarize inspect analyse analyze explain",
        (("paths", "relative text path[]"),), (("result", "string"),), "workspace and provider approval",
        "Sends selected text to the approved provider", "provider usage remains", 180,
        "8 paths; 4,000 result characters", "Review app.py"),
    "usage.quote": Tool(
        "Quote a route and budget from local limits", ("quote",), "cost estimate quote budget reservation",
        (("request", "string"),), (("estimate", "string"),), "local user",
        "Reads limits; issues no model call", "read-only", None, "one estimate", "Estimate the cost of fixing app.py"),
    "usage.show": Tool(
        "Show rolling usage and available provider quota", ("usage",), "usage quota tokens allowance limits",
        (("provider", "approved provider"),), (("usage", "string"),), "local user",
        "Reads ledger and queries provider quota when available", "read-only", 12, "one usage summary", "Show usage"),
    "task.report": Tool(
        "Record evidence and seal a task report for delivery", (), "report results evidence checkpoint close delivery",
        (("task", "current task handle"), ("status", "task status"), ("result", "string")),
        (("report", "task-local report reference"),), "supervisor",
        "Commits evidence and a delivery receipt", "journal retained", None, "500 result characters",
        "Report a completed note"),
    "desktop.launch": Tool(
        "Open an approved desktop app", ("launch",), "open launch app calculator browser terminal",
        (("app", "approved app name"),), (("result", "string"),), "desktop action approval",
        "Launches an application", "irreversible", 180, "one action receipt", "Open calculator"),
    "desktop.folder": Tool(
        "Open an approved folder", ("open_folder",), "folder documents downloads explorer",
        (("folder", "approved folder name"),), (("result", "string"),), "desktop action approval",
        "Opens a folder window", "irreversible", 180, "one action receipt", "Open Downloads folder"),
    "desktop.volume": Tool(
        "Set the output volume", ("volume",), "set volume speaker sound percent",
        (("percent", "integer 0–100"),), (("result", "string"),), "desktop action approval",
        "Changes volume on the active output", "restore if the output and state still match",
        180, "one action receipt", "Set volume to 50 percent"),
    "desktop.fullscreen": Tool(
        "Toggle fullscreen for the active window", ("fullscreen",), "fullscreen window",
        (("action", "toggle"),), (("result", "string"),), "desktop action approval",
        "Changes active window fullscreen state", "restore if the active window and state still match",
        180, "one action receipt", "Toggle fullscreen"),
    "desktop.media": Tool(
        "Control media playback", ("media",), "media playback music play pause track next previous",
        (("action", "play | pause | toggle | next | previous"),), (("result", "string"),),
        "desktop action approval", "Changes playback or track",
        "playback can be restored if its state still matches; track skips are irreversible",
        180, "one action receipt", "Pause media"),
}
_RELEASES = {"1.0.0": _V1, VERSION: {**_V1, "web.lookup": Tool(
    "Answer a question using a background web worker", ("web_lookup",),
    "web internet online lookup search weather forecast score latest current sources compare definition time",
    (("question", "string"), ("tier", "quick | research")),
    (("answer", "plain text"), ("sources", "HTTPS URL[]")),
    "read-only lookup requested by the local user", "Submits the question to the lookup provider",
    "provider usage remains", 60, "450 answer characters and up to 5 sources", "What's the weather in Perth today?",
)}}


def _release(version):
    try:
        return _RELEASES[version]
    except (KeyError, TypeError):
        raise ValueError("This task's pinned tool catalog version is unavailable.") from None


def pin(plan):
    version = plan.get("catalog_version", "1.0.0")
    _release(version)
    return version


def select(name, version=VERSION):
    tool = _release(version).get(name)
    if tool is None:
        raise ValueError("That tool is unavailable in this catalog version.")
    return tool.schema(name, version)


def for_kind(kind, version=VERSION):
    return next((name for name, tool in _release(version).items() if kind in tool.kinds), None)


def search(operation, version=VERSION, *, kinds=()):
    words = set(re.findall(r"[a-z0-9]+", operation.lower()[:4000]))
    ranked = []
    for name, tool in _release(version).items():
        if kinds and not set(tool.kinds).intersection(kinds):
            continue
        terms = set(tool.keywords.split())
        score = len(words & terms)
        if score:
            ranked.append((-score, name, tool))
    return [tool.summary(name, version) for _, name, tool in sorted(ranked)[:MATCH_LIMIT]]


def summaries(version=VERSION):
    return [tool.summary(name, version) for name, tool in _release(version).items()]
