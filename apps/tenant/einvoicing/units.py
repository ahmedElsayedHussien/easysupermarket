"""The ETA unit types (data/unit_types.json, the official file as downloaded): the only list a unit code is checked
against — the units screen, the document builder and the simulation."""
import json
from functools import lru_cache
from pathlib import Path

UNIT_TYPES_FILE = Path(__file__).resolve().parent / 'data' / 'unit_types.json'
UNKNOWN_UNIT = 'كود الوحدة مش في قايمة الضرايب'


@lru_cache(maxsize=1)
def unit_codes():
    """{code: label} of every ETA unit type, in the file's order."""
    with open(UNIT_TYPES_FILE, encoding='utf-8-sig') as f:
        rows = json.load(f)
    return {r['code']: ' / '.join(p for p in ((r.get('desc_ar') or '').strip(), (r.get('desc_en') or '').strip()) if p)
            for r in rows}


def unit_choices():
    return [('', '— يتعرف من اسم الوحدة —')] + [(c, f'{c} — {label}') for c, label in unit_codes().items()]
