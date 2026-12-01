"""别名档案的发布合并与事件时钟。

合并规则与餐品档案一致：全量 ``aliases`` 与增量 ``alias_changes`` 不能同时出现；
增量事件携带 ``at`` 事件时钟，迟到的旧事件（时钟不晚于已应用事件）被拒绝，
因此一条已停用（withdraw）的别名不可能被晚到的旧 upsert 重新启用。
"""
from ..domain import InputError, integer, object_value, rows, wording
from .contracts import DishAlias, parse_aliases


def _validated(raw):
    return DishAlias.parse(raw)


def merge_aliases(current, patch, effective=None):
    """返回 (新别名行列表, 别名时钟, 拒绝原因)。"""
    has_full = 'aliases' in patch
    has_delta = 'alias_changes' in patch
    if has_full and has_delta:
        raise InputError('use replacement or delta for aliases, not both')
    rejected = []
    if has_full:
        incoming, rejected = parse_aliases(rows(patch['aliases'], 'aliases'))
        by_id = dict(incoming)
        clocks = {key: alias.updated for key, alias in incoming.items()}
    else:
        by_id, base_rejected = parse_aliases(current.get('aliases', []))
        rejected.extend(base_rejected)
        clocks = dict(current.get('alias_clocks', {}))
    for serial, event in enumerate(rows(patch.get('alias_changes', []), 'alias_changes'), 1):
        try:
            key, instant, alias = _decode(event)
        except InputError as exc:
            rejected.append(f'alias delta {serial}: {exc}')
            continue
        if effective is not None and instant > effective:
            rejected.append(f'{key}: alias delta recorded after activation')
            continue
        if instant <= clocks.get(key, -1):
            # 晚到的旧记录：既不能覆盖新状态，也不能重新启用已停用别名。
            rejected.append(f'{key}: stale or repeated alias delta')
            continue
        clocks[key] = instant
        if alias is None:
            by_id.pop(key, None)
        else:
            by_id[key] = alias
    ledger = [_as_row(by_id[key]) for key in sorted(by_id)]
    return ledger, clocks, rejected


def _decode(event):
    raw = object_value(event, 'alias change envelope')
    verb = raw.get('action')
    if verb not in ('upsert', 'withdraw'):
        raise InputError('unknown alias action')
    payload = object_value(raw.get('record', {}), 'alias record in change')
    key = wording(raw.get('id', payload.get('id', '')), 'alias reference', 80)
    if not key:
        raise InputError('empty alias reference')
    instant = raw.get('at', payload.get('updated', 0))
    instant = integer(instant, 'alias change timestamp')
    if verb == 'withdraw':
        return key, instant, None
    if payload.get('id') not in (None, key):
        raise InputError('alias id conflicts with change envelope')
    record = dict(payload, id=key, updated=instant)
    return key, instant, _validated(record)


def _as_row(alias):
    row = {'id': alias.key, 'name': alias.name, 'targets': sorted(alias.targets),
           'begin': alias.begin, 'until': alias.until, 'updated': alias.updated}
    if alias.roles:
        row['roles'] = sorted(alias.roles)
    return row
