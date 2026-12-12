"""Deterministic model availability check.

No model is ever asked anything here. The only network traffic is one read-only
OpenCode Go catalog request. Nothing is switched: a missing or paid model is only
reported, and the user picks any replacement.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from typing import Callable

from . import providers
from . import userconfig

RESULT_FILE = 'model-check.json'
OK, MISSING, NOT_FREE, UNVERIFIABLE = 'ok', 'missing', 'not_free', 'unverifiable'
LABELS = {OK: 'ok', MISSING: 'missing', NOT_FREE: 'no longer free', UNVERIFIABLE: 'unverifiable'}
PROBLEMS = (MISSING, NOT_FREE)  # The statuses that mean a model is gone. Unverifiable is not a loss.
PROVIDER_NAMES = {'opencode': 'OpenCode Go', 'claude': 'Claude Code', 'codex': 'Codex'}
MODEL_NAME = r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}'
VERSION = 1


def pair_key(provider: str, role: str) -> str:
    return f'model_{provider}_{role}'


def web_key(tier: str) -> str:
    return f'web_model_{tier}'


@dataclass(frozen=True)
class Slot:
    provider: str
    role: str  # companion, specialist, quick or research
    model: str
    web: bool = False

    @property
    def key(self) -> str:
        return f'web.{self.role}' if self.web else f'{self.provider}.{self.role}'

    @property
    def where(self) -> str:
        if self.web:
            return f'{PROVIDER_NAMES[self.provider]} web lookup ({self.role})'
        return f'{PROVIDER_NAMES[self.provider]} {self.role}'


def parse_key(key: str) -> tuple[str, str, bool]:
    """Turn 'opencode.companion' or 'web.quick' into (provider, role, web). Raises ValueError."""
    head, _, role = str(key).partition('.')
    if head == 'web' and role in providers.WEB_MODELS:
        return providers.WEB_PROVIDER, role, True
    if head in providers.MODEL_PAIRS and role in providers.ROLES:
        return head, role, False
    raise ValueError('That is not a model slot Nori knows.')


class SettingsUnreadable(Exception):
    pass


def read_settings(directory) -> dict:
    """Read Nori's settings without creating or changing anything. No state yet means the defaults."""
    path = Path(directory) / 'tasks.sqlite3'
    if not path.exists():
        return {}
    try:
        db = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5)
        try:
            return {key: json.loads(value) for key, value in db.execute('SELECT key,value FROM settings')}
        finally:
            db.close()
    except (sqlite3.Error, ValueError) as exc:
        raise SettingsUnreadable(type(exc).__name__) from None


def configured_slots(settings: dict, *, all_presets: bool = False) -> list[Slot]:
    """Every model Nori is configured to use: the active pair and the web lookup models."""
    selected = settings.get('provider')
    if selected not in providers.MODEL_PAIRS:
        selected = providers.DEFAULT_MODEL_PAIR
    slots = []
    for preset in (providers.MODEL_PAIRS if all_presets else [selected]):
        for role, default in zip(providers.ROLES, providers.MODEL_PAIRS[preset]):
            slots.append(Slot(preset, role, settings.get(pair_key(preset, role)) or default))
    for tier, default in providers.WEB_MODELS.items():
        slots.append(Slot(providers.WEB_PROVIDER, tier, settings.get(web_key(tier)) or default, web=True))
    return slots


def _records(catalog: dict, model: str) -> list[dict]:
    return [record for record in catalog['data'] if isinstance(record, dict) and record.get('id') == model]


def classify(slot: Slot, catalog: dict | None, error: str = '') -> dict:
    """Status of one configured model. `catalog` is the live OpenCode Go catalog, if it could be read."""
    row = {'slot': slot.key, 'provider': slot.provider, 'role': slot.role, 'web': slot.web,
           'model': slot.model, 'where': slot.where}
    if slot.provider != 'opencode':
        row.update(status=UNVERIFIABLE, detail=(
            f'{PROVIDER_NAMES[slot.provider]} has no read-only model list that Nori can use with its '
            f'subscription sign-in, so {slot.model} is not checked. Nothing was marked unavailable.'))
        return row
    if catalog is None or not isinstance(catalog.get('data'), list):
        row.update(status=UNVERIFIABLE, detail=(
            (error or 'The OpenCode Go catalog was unreadable.') +
            f' {slot.model} could not be checked, and nothing was marked unavailable.'))
        return row
    found = _records(catalog, slot.model)
    if not found:
        row.update(status=MISSING, detail=f'{slot.model} is not listed in the live OpenCode Go catalog.')
    elif len(found) != 1:
        row.update(status=MISSING, detail=f'{slot.model} is listed more than once in the OpenCode Go catalog.')
    else:
        row['name'] = found[0].get('name') if isinstance(found[0].get('name'), str) else slot.model
        effort = providers.GO_EFFORT[slot.role]
        if providers._go_free_chat(found[0], effort):
            row.update(status=OK, detail=f'{slot.model} is listed as free chat.')
        else:
            row.update(status=NOT_FREE, detail=(
                f'{slot.model} is still listed, but no longer as free chat for the {slot.role} route '
                f'(reasoning effort {effort}). Using it could be charged.'))
    return row


def free_alternatives(catalog: dict | None, role: str, exclude=()) -> list[dict]:
    """Models that the live catalog lists as free chat for this role, by exactly the rule calls use."""
    if catalog is None or not isinstance(catalog.get('data'), list):
        return []
    effort = providers.GO_EFFORT[role]
    seen = {}
    for record in catalog['data']:
        if not isinstance(record, dict) or not isinstance(record.get('id'), str):
            continue
        model = record['id']
        if model in exclude or not providers._go_free_chat(record, effort):
            continue
        if len(_records(catalog, model)) != 1:
            continue
        name = record.get('name') if isinstance(record.get('name'), str) else model
        seen[model] = {'id': model, 'name': name, 'label': f'{name} ({model}) - free chat, $0 in the live catalog'}
    return sorted(seen.values(), key=lambda alternative: alternative['id'])


async def read_catalog() -> tuple[dict | None, str]:
    """One read-only catalog request. Returns (catalog, '') or (None, reason). Never raises."""
    try:
        headers = await providers._go_headers()
        return await asyncio.to_thread(providers._go_catalog, headers), ''
    except providers.ProviderError as exc:
        return None, f'Could not read the OpenCode Go catalog ({exc}).'
    except Exception as exc:  # A check must never crash its caller.
        return None, f'Could not read the OpenCode Go catalog ({type(exc).__name__}).'


async def verify(provider: str, role: str, model: str, web: bool = False) -> dict:
    """Check one named model against live data. The only gate for choosing a replacement."""
    slot = Slot(provider, role, model, web)
    catalog, error = (await read_catalog()) if provider == 'opencode' else (None, '')
    return classify(slot, catalog, error)


def _now() -> tuple[float, str]:
    now = datetime.now(userconfig.timezone())
    return now.timestamp(), now.strftime('%Y-%m-%d %H:%M %Z')


def signature(rows: list[dict]) -> str:
    return ';'.join(sorted(f"{row['slot']}:{row['model']}:{row['status']}" for row in rows
                           if row['status'] in PROBLEMS))


async def check(settings: dict, *, all_presets: bool = False, unreadable: str = '') -> dict:
    """Check every configured model once. Returns the result record.

    `unreadable` is set when Nori's settings could not be read: the models in use are then not known,
    so every slot is reported unverifiable instead of checking the defaults in their place.
    """
    slots = configured_slots(settings, all_presets=all_presets)
    if unreadable:
        catalog, error = None, ''
        rows = [{'slot': slot.key, 'provider': slot.provider, 'role': slot.role, 'web': slot.web,
                 'model': slot.model, 'where': slot.where, 'status': UNVERIFIABLE,
                 'detail': (f"Nori's settings could not be read ({unreadable}), so the models in use are not "
                            'known and the defaults were not checked in their place. Nothing was marked unavailable.')}
                for slot in slots]
    else:
        catalog, error = (await read_catalog()) if any(slot.provider == 'opencode' for slot in slots) else (None, '')
        rows = [classify(slot, catalog, error) for slot in slots]
    alternatives = {row['slot']: free_alternatives(catalog, row['role'], exclude={row['model']})
                    for row in rows if row['status'] in PROBLEMS}
    problems = [row['slot'] for row in rows if row['status'] in PROBLEMS]
    code = 1 if problems else 2 if any(row['status'] == UNVERIFIABLE for row in rows) else 0
    stamp, text = _now()
    return {'version': VERSION, 'checked_at': stamp, 'checked_text': text,
            'provider': settings.get('provider') if settings.get('provider') in providers.MODEL_PAIRS
            else providers.DEFAULT_MODEL_PAIR,
            'exit_code': code, 'models': rows, 'problems': problems, 'alternatives': alternatives,
            'signature': signature(rows)}


def load_result(directory) -> dict | None:
    try:
        value = json.loads((Path(directory) / RESULT_FILE).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) and value.get('version') == VERSION else None
    except (OSError, ValueError):
        return None


def save_result(directory, result: dict) -> None:
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory, prefix='.model-check.')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            json.dump(result, out, ensure_ascii=False, indent=1)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, directory / RESULT_FILE)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def message(result: dict) -> tuple[str, str]:
    """Plain title and body for a warning about the models that are gone."""
    gone = [row for row in result['models'] if row['status'] in PROBLEMS]
    lines = []
    for row in gone:
        reason = 'is no longer listed' if row['status'] == MISSING else 'is no longer free'
        lines.append(f"{row['where']} model {row['model']} {reason}.")
    title = 'Nori: a free model is gone' if len(gone) == 1 else 'Nori: free models are gone'
    return title, ' '.join(lines) + ' Nothing was switched. Open Nori or run nori check-models to choose a replacement.'


def notify_desktop(title: str, body: str, runner: Callable = subprocess.run) -> bool:
    try:
        completed = runner(['notify-send', '--app-name=Nori', '--urgency=critical', '--icon=dialog-warning',
                            title, body], timeout=8, check=False, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=providers._environment())
        return completed.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


async def run(directory, *, all_presets: bool = False, notify: str = 'never',
              notifier: Callable[[str, str], bool] | None = None) -> dict:
    """Check, record the result and warn. `notify` is never, changed (only a new problem) or always.

    Adds 'new_problems' (the problem set differs from the last recorded result) and 'notified'.
    """
    previous = load_result(directory)
    try:
        settings, unreadable = read_settings(directory), ''
    except SettingsUnreadable as exc:
        settings, unreadable = {}, str(exc)
    result = await check(settings, all_presets=all_presets, unreadable=unreadable)
    result['new_problems'] = bool(result['problems']) and (previous or {}).get('signature') != result['signature']
    result['notified'] = False
    if result['problems'] and (notify == 'always' or (notify == 'changed' and result['new_problems'])):
        title, body = message(result)
        result['notified'] = bool(await asyncio.to_thread(notifier or notify_desktop, title, body))
    save_result(directory, result)
    return result


def table(result: dict) -> str:
    lines = [f"Nori model check, {result['checked_text']}"]
    for row in result['models']:
        lines.append(f"  {LABELS[row['status']]:<13} {row['where']:<34} {row['model']}")
        if row['status'] != OK:
            lines.append(f"                {row['detail']}")
    for slot in result['problems']:
        options = result['alternatives'].get(slot) or []
        if options:
            lines.append(f'Verified free alternatives for {slot}: ' + ', '.join(a['id'] for a in options))
        else:
            lines.append(f'No verified free alternative is listed right now for {slot}.')
    if result['problems']:
        lines.append('Nothing was switched. Choose a replacement with nori model-pair PRESET ROLE MODEL '
                     '(or nori web-models TIER MODEL), or from the card in Nori.')
    elif result['exit_code'] == 2:
        lines.append('Some models cannot be checked read-only. Nothing is marked unavailable.')
    return '\n'.join(lines)
