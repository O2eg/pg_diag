"""Read the installed content contract, without executing a diagnostic item."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pg_diag.content_loader import iter_report_items, load_content
from pg_diag.planner import collection_requirements, report_item_type
from .common import ServiceError


@lru_cache(maxsize=1)
def content():
    return load_content(Path(__file__).resolve().parents[1] / 'content')


@lru_cache(maxsize=1)
def catalog():
    pack = content()
    commands = ['one-shot', 'snapshots', 'logs']
    compatible = {}
    for command in commands:
        requirements = collection_requirements(pack, mode=command, collection_mode='local')
        compatible[command] = set(requirements.host_item_ids + requirements.database_item_ids)
    sources = {'query': pack.queries, 'script': pack.scripts,
               'metric': pack.metrics, 'python': pack.pythons}
    items = []
    for section, _, item_id, item in iter_report_items(pack):
        kind = next(k for k in sources if k in item)
        manifest = sources[kind].get(item[kind], {})
        items.append({'id': item_id, 'section': section,
                      'title': item.get('title') or manifest.get('title') or item_id,
                      'type': report_item_type(pack, kind, item),
                      'modes': [mode for mode in commands if item_id in compatible[mode]],
                      'tags': item.get('tags', [])})
    return {'items': items, 'tags': sorted({t for i in items for t in i['tags']}),
            'commands': commands,
            'item_types': ['table', 'text', 'chart', 'delta']}


def validate_selection(selection, command):
    if not isinstance(selection, dict):
        raise ServiceError('invalid_config', 'selection must be a mapping')
    if set(selection) - {'all', 'item_ids', 'tags', 'item_types'}:
        raise ServiceError('invalid_config', 'Unknown selection field')
    if len(set(selection) & {'all', 'item_ids', 'tags'}) != 1:
        raise ServiceError('invalid_config', 'Select all, item_ids or tags exclusively')
    if 'all' in selection and selection['all'] is not True:
        raise ServiceError('invalid_config', 'selection.all must be true')
    for key in ('item_ids', 'tags', 'item_types'):
        if key in selection:
            values = selection[key]
            if (not isinstance(values, list) or not values or len(values) > 1000
                    or not all(isinstance(v, str) for v in values)):
                raise ServiceError('invalid_config', f'{key} must be a nonempty list of strings')
    known = catalog()
    if set(selection.get('item_ids', [])) - {i['id'] for i in known['items']}:
        raise ServiceError('invalid_config', 'Unknown item ID')
    if {s.lower() for s in selection.get('tags', [])} - {t.lower() for t in known['tags']}:
        raise ServiceError('invalid_config', 'Unknown tag')
    if set(selection.get('item_types', [])) - set(known['item_types']):
        raise ServiceError('invalid_config', 'Unknown item type')
    try:
        requirements = collection_requirements(
            content(), mode=command, collection_mode='local',
            item_id=selection.get('item_ids'), tags=selection.get('tags'),
            item_type=selection.get('item_types'))
    except ValueError as exc:
        raise ServiceError('invalid_config', str(exc)) from exc
    if requirements.selected_item_count == 0 or not requirements.targets:
        raise ServiceError('invalid_config', 'Selection has no items compatible with this mode')
