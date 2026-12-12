"""Disposable text session for trying the local companion and approval flow."""
import tempfile
from pathlib import Path

from .store import Store
from .supervisor import Supervisor


class SilentVoice:
    async def close(self):
        pass


class OfflineRequest(ValueError):
    tokens = 0


async def offline_infer(*args):
    raise OfflineRequest('Practice mode is offline. Try “take a note” or “show task history”.')


async def offline_quota(provider):
    return 'Practice session is offline.'


async def practice():
    with tempfile.TemporaryDirectory(prefix='nori-practice-') as directory:
        workspace = Path(directory) / 'notebook'
        workspace.mkdir()
        store = Store(Path(directory) / 'state')
        store.set('workspace', str(workspace))
        store.set('muted', True)

        def show(event):
            if event['text']:
                print('Nori>', event['text'])
            if event['proposal']:
                print('Type yes to approve, or no to cancel.')

        core = Supervisor(store, show, SilentVoice(), offline_infer, offline_quota,
                          allowed_actions={'note', 'list', 'read', 'control'})
        print('Offline practice. Files and history last until you exit.')
        print('Try “take a note”. Use /details for the full response or /quit to finish.')
        try:
            while True:
                try:
                    line = input('You> ').strip()
                except EOFError:
                    break
                if line == '/quit':
                    break
                if line == '/details':
                    print(core.detail or 'No details yet.')
                elif line:
                    try:
                        await core.request(line)
                        if core.worker:
                            await core.worker
                    except ValueError as exc:
                        print('Nori>', exc)
        finally:
            await core.close()
            store.db.close()
