"""别名档案与生效索引。

别名是运营方发布的「叫法 → 餐品」映射。每条别名都带事件时钟
（``updated``）、生效窗口（``begin``/``until``）和可访问角色（``roles``），
与餐品档案共用同一套发布/回滚快照，因此回滚会整体恢复别名视图。
"""
from dataclasses import dataclass

from ..domain import InputError, integer, object_value, string_set, wording, terms


@dataclass(frozen=True)
class DishAlias:
    key: str
    name: str
    name_terms: tuple[str, ...]
    targets: frozenset[str]
    roles: frozenset[str]
    begin: int
    until: int
    updated: int

    @classmethod
    def parse(cls, raw):
        object_value(raw, 'alias')
        key = wording(raw.get('id', ''), 'alias id', 80)
        name = wording(raw.get('name', raw.get('label', '')), 'alias name', 200)
        if not key or not name:
            raise InputError('alias id and name required')
        targets = string_set(raw.get('targets', []), 'alias targets')
        if not targets:
            raise InputError('alias must point at least one meal')
        begin = integer(raw.get('begin', 0), 'alias begin')
        until = integer(raw.get('until', 2**52), 'alias until')
        if begin >= until:
            raise InputError('invalid alias effective interval')
        updated = integer(raw.get('updated', begin), 'alias updated')
        return cls(key, name, tuple(terms(name)), targets,
                   string_set(raw.get('roles', []), 'alias roles'), begin, until, updated)

    def live_at(self, at):
        return self.begin <= at < self.until and self.updated <= at


def parse_aliases(raw, label='aliases', ceiling=1000):
    if not isinstance(raw, (list, tuple)) or len(raw) > ceiling:
        raise InputError(f'{label}: invalid list length')
    parsed, rejected = {}, []
    for index, row in enumerate(raw):
        try:
            alias = DishAlias.parse(row)
        except InputError as reason:
            rejected.append(f'{label} row {index + 1}: {reason}')
            continue
        if alias.key in parsed:
            rejected.append(f'{alias.key}: duplicate alias id')
            continue
        parsed[alias.key] = alias
    return parsed, rejected


@dataclass(frozen=True)
class AliasIndex:
    """查询时刻可见且生效的别名视图，按归一叫法建索引。"""
    by_term: dict
    aliases: tuple

    @classmethod
    def build(cls, frame, at, actor):
        entries, _ = parse_aliases(frame.data.get('aliases', []))
        visible = tuple(sorted(
            (alias for alias in entries.values()
             if alias.live_at(at) and (not alias.roles or bool(alias.roles & actor.roles))),
            key=lambda alias: alias.key))
        by_term = {}
        for alias in visible:
            for word in alias.name_terms:
                by_term.setdefault(word, []).append(alias)
        return cls(by_term, visible)

    def matching(self, words):
        """返回查询词命中的、去重后的别名。"""
        hits = {}
        for word in words:
            for alias in self.by_term.get(word, ()):
                hits.setdefault(alias.key, alias)
        return tuple(hits.values())

    def targets_for(self, aliases, visible_keys):
        """把别名展开成调用方当前可见的餐品键，隐藏专供菜不外泄。"""
        result = set()
        for alias in aliases:
            result.update(alias.targets & visible_keys)
        return result

    def avoided_targets(self, avoided, visible_keys):
        """回避词命中的别名所指的餐品；停用/不可见别名不产生约束。

        回避项既可以是别名 id，也可以是别称原文，统一拆词后与别名叫法比对，
        同时保留整串与别名 id 的直接相等判断。
        """
        wanted_terms, wanted_ids = set(), set(avoided)
        for phrase in avoided:
            wanted_terms.update(terms(phrase))
        hits = {}
        for alias in self.aliases:
            if alias.key in wanted_ids or (wanted_terms & set(alias.name_terms)):
                hits.setdefault(alias.key, alias)
        return self.targets_for(tuple(hits.values()), visible_keys)
