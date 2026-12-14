import os
import sys
import traceback
from pathlib import Path

log = Path('trace_import.log')
log.write_text('start\n', encoding='utf-8')

for name in ['dotenv', 'flask', 'socketio', 'app']:
    try:
        __import__(name)
        with log.open('a', encoding='utf-8') as f:
            f.write(f'imported {name}\n')
    except Exception as exc:
        with log.open('a', encoding='utf-8') as f:
            f.write(f'failed {name}: {exc}\n')
            traceback.print_exc(file=f)
        break

try:
    import app
    with log.open('a', encoding='utf-8') as f:
        f.write('imported app module\n')
except Exception as exc:
    with log.open('a', encoding='utf-8') as f:
        f.write(f'failed app import: {exc}\n')
        traceback.print_exc(file=f)
