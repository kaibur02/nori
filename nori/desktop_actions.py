"""Bounded local desktop actions with durable, compare-before-undo receipts."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path


APPLICATIONS = {
    "calculator": "omacalc",
    "browser": "chromium",
    "file manager": "nautilus",
    "terminal": "foot",
}
FOLDERS = {"home": Path.home(), "downloads": Path.home() / "Downloads",
           "documents": Path.home() / "Documents", "desktop": Path.home() / "Desktop"}
RECEIPT_TABLE = "desktop_action_receipts"
MEDIA_PREFIX = "org.mpris.MediaPlayer2."
MEDIA_METHODS = {"play": "Play", "pause": "Pause", "toggle": "PlayPause",
                 "next": "Next", "previous": "Previous", "stop": "Stop"}


def parse(text: str) -> dict | None:
    """Parse a narrow local desktop command; never accepts executable text or paths."""
    value = " ".join(text.strip().lower().rstrip(".!?").split())
    if not value:
        return None

    folder_match = re.fullmatch(
        r"(?:please )?(?:open|show|go to) (?:my |the )?(home|downloads|documents|desktop|workspace|current workspace|project folder)",
        value,
    )
    if folder_match:
        target = folder_match.group(1)
        if target in ("workspace", "current workspace", "project folder"):
            return {"kind": "open_folder", "folder": "workspace"}
        return {"kind": "open_folder", "folder": target}

    fullscreen_match = re.fullmatch(
        r"(?:please )?(?:toggle|switch) (?:this |the |active )?(?:window )?full[ -]?screen|"
        r"(?:please )?(?:make|put) (?:this |the |active )?window full[ -]?screen",
        value,
    )
    if fullscreen_match:
        return {"kind": "fullscreen", "action": "toggle"}

    media_patterns = (
        (r"(?:please )?(?:pause|stop) (?:the )?(?:music|media|playback|track)", "pause"),
        (r"(?:please )?(?:play|resume) (?:the )?(?:music|media|playback|track)", "play"),
        (r"(?:please )?(?:toggle|play.?pause) (?:the )?(?:music|media|playback)", "toggle"),
        (r"(?:please )?(?:skip|play) (?:to )?next(?: track)?", "next"),
        (r"(?:please )?(?:play )?previous(?: track)?", "previous"),
        (r"(?:please )?next track", "next"),
    )
    for pattern, verb in media_patterns:
        if re.fullmatch(pattern, value):
            return {"kind": "media", "action": verb}

    launch = re.fullmatch(r"(?:please )?(?:open|launch|start) (?:the |my )?(calculator|browser|file manager|terminal)", value)
    if launch:
        return {"kind": "launch", "app": launch.group(1)}

    volume = re.fullmatch(r"(?:please )?(?:set )?(?:the )?(?:output )?volume\s*(?:to|at|=)?\s*(\d{1,3})\s*(?:%|percent)?", value)
    if volume:
        percent = int(volume.group(1))
        if 0 <= percent <= 100:
            return {"kind": "volume", "percent": percent}
    return None


def describe(plan: dict) -> str:
    """Return the approval wording for a validated local desktop plan."""
    kind = plan.get("kind")
    if kind == "launch":
        _validate_plan(plan)
        return f"Open your {plan['app']}? Opening an app cannot be undone by Nori; close it yourself if needed."
    if kind == "open_folder":
        _validate_plan(plan)
        name = "current approved workspace" if plan["folder"] == "workspace" else plan["folder"]
        return f"Open your {name} folder? Folder launches cannot be undone by Nori; close the window yourself if needed."
    if kind == "volume":
        _validate_plan(plan)
        return f"Set the output volume to {plan['percent']}%? Nori can restore the prior volume unless it changes afterward."
    if kind == "fullscreen":
        _validate_plan(plan)
        return "Toggle fullscreen for the active window? Nori can restore its prior state unless you change it afterward."
    if kind == "media":
        _validate_plan(plan)
        verb = plan["action"]
        if verb in ("next", "previous"):
            return f"Skip to the {verb} track? Track changes cannot be undone by Nori."
        return f"{verb.capitalize()} media playback? Nori can restore the prior playback state unless it changes afterward."
    raise ValueError("Unsupported desktop action.")


def _validate_plan(plan: dict) -> None:
    if not isinstance(plan, dict):
        raise ValueError("Invalid desktop action.")
    kind = plan.get("kind")
    if kind == "launch" and plan.get("app") in APPLICATIONS:
        return
    if kind == "open_folder" and plan.get("folder") in (*FOLDERS.keys(), "workspace"):
        return
    if kind == "volume" and type(plan.get("percent")) is int and 0 <= plan["percent"] <= 100:
        return
    if kind == "fullscreen" and plan.get("action") == "toggle":
        return
    if kind == "media" and plan.get("action") in MEDIA_METHODS:
        return
    raise ValueError("Invalid or unsupported desktop action.")


def _ensure_receipts(store) -> None:
    with store.db:
        store.db.execute(f"""CREATE TABLE IF NOT EXISTS {RECEIPT_TABLE} (
            task INTEGER PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
            before_state TEXT, after_state TEXT, status TEXT NOT NULL, created REAL NOT NULL
        )""")


def _receipt(store, number, kind, target, before_state=None):
    _ensure_receipts(store)
    with store.db:
        try:
            store.db.execute(
                f"INSERT INTO {RECEIPT_TABLE}(task,kind,target,before_state,status,created) VALUES(?,?,?,?,?,?)",
                (number, kind, target, json.dumps(before_state, sort_keys=True), "prepared", time.time()),
            )
        except Exception as exc:
            if store.db.execute(f"SELECT 1 FROM {RECEIPT_TABLE} WHERE task=?", (number,)).fetchone():
                raise ValueError("This desktop action already has a receipt and cannot be repeated.") from None
            raise


def _finish_receipt(store, number, after_state, status="completed"):
    with store.db:
        store.db.execute(
            f"UPDATE {RECEIPT_TABLE} SET after_state=?,status=? WHERE task=? AND status='prepared'",
            (json.dumps(after_state, sort_keys=True), status, number),
        )


def _read_receipt(store, number, recovery):
    _ensure_receipts(store)
    row = store.db.execute(f"SELECT * FROM {RECEIPT_TABLE} WHERE task=?", (number,)).fetchone()
    states = ("completed", "restoring", "undone") if recovery else ("completed", "restoring")
    if not row or row["status"] not in states:
        raise ValueError("There is no completed desktop action receipt to undo.")
    return row, json.loads(row["before_state"] or "null"), json.loads(row["after_state"] or "null")


class DesktopTools:
    """Small typed adapter over fixed desktop utilities; commands never pass a shell."""

    async def _run(self, *argv: str) -> str:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                output, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        except (OSError, asyncio.TimeoutError):
            raise ValueError("The desktop control is unavailable or did not respond.") from None
        if proc.returncode:
            raise ValueError("The desktop control failed. Check its availability and try again.")
        return output.decode("utf-8", errors="replace")[:32768]

    async def launch(self, executable: str, *arguments: str) -> None:
        if executable not in ("omacalc", "chromium", "nautilus", "foot", "xdg-open"):
            raise ValueError("That application is not available to Nori.")
        path = shutil.which(executable)
        if not path:
            raise ValueError("That application is not installed on this PC.")
        # A transient user service detaches and reaps applications without a shell.
        await self._run("systemd-run", "--user", "--collect", "--quiet", "--", path, *arguments)

    async def default_sink(self) -> str:
        data = await self._run("wpctl", "inspect", "@DEFAULT_AUDIO_SINK@")
        found = re.search(r"(?m)^id\s+(\d+),", data)
        if not found:
            raise ValueError("No default audio output is available.")
        return found.group(1)

    async def volume_state(self, sink: str) -> dict:
        output = await self._run("wpctl", "get-volume", sink)
        match = re.search(r"(?m)^Volume:\s*([0-9]+(?:\.[0-9]+)?)(?:\s+\[MUTED\])?", output)
        if not match:
            raise ValueError("Could not read the output volume.")
        return {"value": float(match.group(1)), "muted": "[MUTED]" in output}

    async def set_volume_state(self, sink: str, state: dict) -> None:
        value = state["value"]
        if not isinstance(value, (int, float)) or not 0 <= value <= 1.5:
            raise ValueError("The saved output volume is invalid.")
        await self._run("wpctl", "set-volume", sink, f"{value:.6f}")
        await self._run("wpctl", "set-mute", sink, "1" if state["muted"] else "0")

    async def media_players(self) -> list[str]:
        output = await self._run(
            "gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
            "--object-path", "/org/freedesktop/DBus", "--method", "org.freedesktop.DBus.ListNames",
        )
        return sorted(set(re.findall(r"'(" + re.escape(MEDIA_PREFIX) + r"[A-Za-z0-9_.-]+)'", output)))

    async def media_state(self, service: str) -> str:
        output = await self._run(
            "gdbus", "call", "--session", "--dest", service,
            "--object-path", "/org/mpris/MediaPlayer2", "--method",
            "org.freedesktop.DBus.Properties.Get", "org.mpris.MediaPlayer2.Player", "PlaybackStatus",
        )
        match = re.search(r"'([A-Za-z]+)'", output)
        if not match or match.group(1) not in ("Playing", "Paused", "Stopped"):
            raise ValueError("The media player did not report its playback state.")
        return match.group(1)

    async def media_call(self, service: str, method: str) -> None:
        if not re.fullmatch(re.escape(MEDIA_PREFIX) + r"[A-Za-z0-9_.-]+", service):
            raise ValueError("Invalid media player.")
        if method not in MEDIA_METHODS.values():
            raise ValueError("Unsupported media operation.")
        await self._run("gdbus", "call", "--session", "--dest", service,
                        "--object-path", "/org/mpris/MediaPlayer2", "--method",
                        f"org.mpris.MediaPlayer2.Player.{method}")

    async def active_window(self) -> dict:
        output = await self._run("hyprctl", "-j", "activewindow")
        try:
            window = json.loads(output)
            address = window.get("address")
            internal = int(window.get("fullscreen", 0))
            client = int(window.get("fullscreenClient", 0))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Could not read the active window state.") from None
        if not address or address == "0x0":
            raise ValueError("There is no active window to change.")
        return {"address": str(address), "internal": internal, "client": client}

    async def set_fullscreen(self, internal: int, client: int) -> None:
        if internal not in range(4) or client not in range(4):
            raise ValueError("The saved window state is invalid.")
        await self._run("hyprctl", "dispatch", "fullscreenstate", str(internal), str(client))


async def _open_folder(plan: dict, store, tools: DesktopTools) -> Path:
    folder = plan["folder"]
    if folder == "workspace":
        raw = store.get("workspace", "")
        if not raw:
            raise ValueError("No approved workspace is selected.")
        path = Path(raw).expanduser().resolve(strict=True)
        if not path.is_dir() or path == Path("/") or path == Path.home():
            raise ValueError("The approved workspace is not a visible project folder.")
    else:
        path = FOLDERS[folder].resolve(strict=True)
        if not path.is_dir():
            raise ValueError(f"Your {folder} folder is unavailable.")
    await tools.launch("xdg-open", str(path))
    return path


async def _choose_player(tools: DesktopTools, action: str) -> tuple[str, str]:
    players = await tools.media_players()
    if not players:
        raise ValueError("No compatible media player is running.")
    states = []
    for service in players:
        try:
            states.append((service, await tools.media_state(service)))
        except ValueError:
            continue
    if not states:
        raise ValueError("No compatible media player is responding.")
    if action in ("pause", "toggle", "next", "previous"):
        candidates = [item for item in states if item[1] == "Playing"]
    else:
        candidates = [item for item in states if item[1] != "Playing"]
    if not candidates and len(states) == 1:
        candidates = states
    if len(candidates) != 1:
        raise ValueError("More than one media player is available. Pause or close the one you do not want to control.")
    return candidates[0]


async def execute(plan: dict, store, number: int, *, tools=None) -> tuple[str, str]:
    """Execute one approved action and record its before/after state before/after side effects."""
    _validate_plan(plan)
    io = tools or DesktopTools()
    kind = plan["kind"]
    if kind == "launch":
        app = plan["app"]
        _receipt(store, number, kind, app)
        await io.launch(APPLICATIONS[app])
        _finish_receipt(store, number, {"launched": app})
        return f"Opened your {app}.", "App launch accepted. It cannot be undone by Nori."
    if kind == "open_folder":
        _receipt(store, number, kind, plan["folder"])
        path = await _open_folder(plan, store, io)
        _finish_receipt(store, number, {"opened": str(path)})
        return f"Opened {path.name or 'your home'}.", "Folder launch accepted. It cannot be undone by Nori."
    if kind == "volume":
        sink = await io.default_sink()
        before = await io.volume_state(sink)
        target = {"value": plan["percent"] / 100.0, "muted": False}
        _receipt(store, number, kind, sink, before)
        await io.set_volume_state(sink, target)
        after = await io.volume_state(sink)
        if after != target:
            raise ValueError("The output volume did not reach the requested value; its receipt is retained.")
        _finish_receipt(store, number, after)
        return f"Set output volume to {plan['percent']}%.", f"Saved a reversible volume receipt for output {sink}."
    if kind == "fullscreen":
        before = await io.active_window()
        target = {"address": before["address"],
                  "internal": 0 if before["internal"] in (2, 3) else 2,
                  "client": 0 if before["internal"] in (2, 3) else 2}
        _receipt(store, number, kind, before["address"], before)
        await io.set_fullscreen(target["internal"], target["client"])
        after = await io.active_window()
        if after != target:
            raise ValueError("The active window changed or did not reach the requested fullscreen state; its receipt is retained.")
        _finish_receipt(store, number, after)
        state = "fullscreen" if target["internal"] == 2 else "windowed"
        return f"Set the active window to {state}.", f"Saved a reversible fullscreen receipt for window {target['address']}."
    if kind == "media":
        action = plan["action"]
        service, before_status = await _choose_player(io, action)
        before = {"service": service, "status": before_status}
        _receipt(store, number, kind, service, before)
        await io.media_call(service, MEDIA_METHODS[action])
        if action in ("next", "previous"):
            after = {"service": service, "status": await io.media_state(service)}
            _finish_receipt(store, number, after)
            return ("Skipped to the next track." if action == "next" else "Went back to the previous track.",
                    "Track changes cannot be undone by Nori.")
        desired = "Playing" if action == "play" else "Paused" if action == "pause" else (
            "Paused" if before_status == "Playing" else "Playing")
        for _ in range(6):
            after_status = await io.media_state(service)
            if after_status == desired:
                break
            await asyncio.sleep(0.05)
        else:
            raise ValueError("The media player did not confirm the requested state; its receipt is retained.")
        after = {"service": service, "status": after_status}
        _finish_receipt(store, number, after)
        return ("Started media playback." if desired == "Playing" else "Paused media playback.",
                f"Saved a reversible playback receipt for {service.rsplit('.', 1)[-1]}.")
    raise ValueError("Unsupported desktop action.")


async def undo_action(plan: dict, store, number: int, *, tools=None, recovery=False) -> str:
    """Restore a reversible desktop action only while its result is still unchanged."""
    _validate_plan(plan)
    io = tools or DesktopTools()
    row, before, after = _read_receipt(store, number, recovery)
    kind = row["kind"]
    def prepare(current, original, written, conflict):
        if current == original and row["status"] in ("restoring", "undone"):
            return False
        if current != written or row["status"] == "undone":
            raise ValueError(conflict)
        with store.db:
            store.db.execute(f"UPDATE {RECEIPT_TABLE} SET status='restoring' WHERE task=?", (number,))
        return True

    if kind in ("launch", "open_folder") or (kind == "media" and plan.get("action") in ("next", "previous")):
        raise ValueError("This action cannot be undone by Nori. Close the app or folder yourself if needed.")
    if kind == "volume":
        sink = await io.default_sink()
        current = await io.volume_state(sink)
        conflict = "The output or volume changed after this task. Its current state is preserved."
        if sink != row["target"]:
            raise ValueError(conflict)
        if prepare(current, before, after, conflict):
            await io.set_volume_state(sink, before)
        if await io.volume_state(sink) != before:
            raise ValueError("Nori could not verify restoration of the original output volume.")
    elif kind == "fullscreen":
        current = await io.active_window()
        conflict = "The active window or fullscreen state changed after this task. Its current state is preserved."
        if current["address"] != row["target"]:
            raise ValueError(conflict)
        if prepare(current, before, after, conflict):
            await io.set_fullscreen(before["internal"], before["client"])
        if await io.active_window() != before:
            raise ValueError("Nori could not verify restoration of the original window state.")
    elif kind == "media":
        service = row["target"]
        current = await io.media_state(service)
        prior = before["status"]
        method = {"Playing": "Play", "Paused": "Pause", "Stopped": "Stop"}[prior]
        if prepare(current, prior, after["status"], "Playback changed after this task. Its current state is preserved."):
            await io.media_call(service, method)
        if await io.media_state(service) != prior:
            raise ValueError("Nori could not verify restoration of the original playback state.")
    else:
        raise ValueError("This desktop action cannot be undone.")
    with store.db:
        store.db.execute(f"UPDATE {RECEIPT_TABLE} SET status='undone' WHERE task=? AND status='restoring'", (number,))
    return f"Restored the original {kind.replace('_', ' ')} state and verified it."
