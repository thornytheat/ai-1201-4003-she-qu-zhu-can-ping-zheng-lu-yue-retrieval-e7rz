"""菜名别称进指引的端到端规则测试。

覆盖需求：
1. 一个别称可能指两道菜，两道都可凭叫法进入候选；
2. 同单既点名又用歧义叫法时，点名菜不会被别名菜挤出指引；
3. 已停用别称不能被晚到的旧记录重新启用（事件时钟拒绝旧 delta）；
4. 普通领餐人不能靠别称越权看到专供菜，匹配理由同样隐藏；
5. 来单声明不吃某个别称时，该叫法所指的菜不进指引。
"""
from tempfile import TemporaryDirectory
from pathlib import Path

from mealrelay.domain import VoucherClerk, InputError
from mealrelay.engine import LunchDesk
from mealrelay.dish_aliases.contracts import AliasIndex
from mealrelay.dish_aliases.service import merge_aliases
from mealrelay.counter_feed.service import resolve
from mealrelay.stock_withdrawals.service import filter_records
from mealrelay.meal_channels.service import retrieve
from mealrelay.lunch_mix.service import rank
from mealrelay.voucher_intake.service import prepare
from tests.runtime_data import CaseData


def card(key, label, roles=None, **meta):
    return {
        'id': key, 'label': label, 'group': 'canteen', 'text': label,
        'tags': ['dish'], 'roles': roles or [], 'begin': 9000, 'until': 30000,
        'updated': 9000,
        'meta': {'capacity': 20, 'reserved': 0, 'buffer': 0, 'handles': [],
                 'channels': ['pickup'], 'counter': 'Counter ' + key,
                 'price_cents': 500, 'subsidy_cents': 100, 'zone': 'east-loop',
                 'distance': 50, **meta},
    }


# 菜名与别称使用互不重合的词，确保停用别称后不会被词面检索“误召回”，
# 从而能干净地验证别名生命周期与回避规则。
DISH_LABELS = {
    'meal-a': 'Porridge set',
    'meal-b': 'Tofu set',
    'meal-c': 'Noodle set',
    'meal-d': 'Care set',
}


def distinct_cards(keys):
    return [card(key, DISH_LABELS[key], roles=['care-line'] if key == 'meal-d' else None)
            for key in keys]


def alias(aid, name, targets, at=9000, roles=None, begin=9000, until=30000):
    row = {'id': aid, 'name': name, 'targets': targets,
           'begin': begin, 'until': until, 'updated': at}
    if roles:
        row['roles'] = roles
    return row


class AliasFixtureBase:
    """自带别名档案的工作台（普通混入类；具体测试类再继承 CaseData）。"""


    def build_desk(self, alias_rows, records=None, roles=('meal-admin',), clock=12000,
                   operator=True):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        path = Path(scratch.name) / 'alias.sqlite'
        desk = LunchDesk(path, lambda: clock)
        records = records if records is not None else distinct_cards(
            ['meal-a', 'meal-b', 'meal-c', 'meal-d'])
        desk.publish({'expected_cursor': 0, 'effective': 9000,
                      'patch': {'records': records, 'aliases': alias_rows}})
        actor = VoucherClerk('clerk', frozenset(roles), operator=operator)
        return desk, actor, clock

    def decide_request(self, desk, actor, text, context=None, at=None):
        body = {'text': text, 'context': context or {'channel': 'pickup'},
                'at': at if at is not None else desk.clock(), 'limit': 4}
        return desk.decide(body, actor)

    def pipeline(self, desk, actor, text, context=None):
        frame, _ = desk.store.frame(desk.clock())
        body = {'text': text, 'context': context or {'channel': 'pickup'}, 'limit': 4}
        query = prepare(body, actor, frame, desk.clock())
        source = resolve(frame, query)
        admitted, denials = filter_records(query, source, frame)
        offers = retrieve(query, source, admitted, frame)
        return query, frame, source, admitted, denials, offers


class TestAmbiguousAlias(AliasFixtureBase, CaseData):
    def setUp(self):
        # “hot bowl” 这个叫法同时指 a 和 b 两道菜。
        self.aliases = [alias('hot-bowl', 'hot bowl', ['meal-a', 'meal-b'])]
        self.desk, self.actor, self.clock = self.build_desk(self.aliases)

    def test_one_call_name_recalls_both_targets(self):
        receipt = self.decide_request(self.desk, self.actor, 'hot bowl')
        ids = {item['id'] for item in receipt['items']}
        self.assertIn('meal-a', ids)
        self.assertIn('meal-b', ids)
        # 匹配理由里带别名证据。
        query, frame, source, admitted, _denials, offers = self.pipeline(
            self.desk, self.actor, 'hot bowl')
        by_key = {offer.record.key: offer for offer in offers}
        for key in ('meal-a', 'meal-b'):
            self.assertIn('alias-match', by_key[key].counter_routes)
            self.assertEqual(by_key[key].handoff_basis['alias_matched'], ['bowl', 'hot'])

    def test_alias_only_hits_do_not_squeeze_out_named_dish(self):
        # 查询既点名 meal-c（Noodle），又用了指向 a/b 的歧义叫法。
        receipt = self.decide_request(self.desk, self.actor, 'noodle hot bowl',
                           context={'channel': 'pickup'}, )
        ids = [item['id'] for item in receipt['items']]
        self.assertIn('meal-c', ids)
        # 点名菜排在所有别名-only 菜之前。
        self.assertEqual(ids[0], 'meal-c')
        # 别名菜仍可进入指引，直到名额填满。
        self.assertTrue({'meal-a', 'meal-b'} & set(ids))

    def test_limit_one_keeps_the_named_dish_not_an_alias_dish(self):
        frame, _ = self.desk.store.frame(self.clock)
        body = {'text': 'noodle hot bowl', 'context': {'channel': 'pickup'}, 'limit': 1}
        query = prepare(body, self.actor, frame, self.clock)
        source = resolve(frame, query)
        admitted, _ = filter_records(query, source, frame)
        offers = retrieve(query, source, admitted, frame)
        choice = rank(query, offers, source, frame)
        self.assertEqual([r.record.key for r in choice.ranked_counters], ['meal-c'])


class TestAliasLifecycle(AliasFixtureBase, CaseData):
    def test_withdrawn_alias_is_not_reactivated_by_late_old_delta(self):
        desk, actor, clock = self.build_desk([alias('hot-bowl', 'hot bowl', ['meal-a'])])
        # 先停用别名（新时钟 10000）。
        desk.publish({'expected_cursor': 1, 'effective': 10000, 'patch': {'alias_changes': [
            {'id': 'hot-bowl', 'action': 'withdraw', 'at': 10000}]}})
        # 晚到的旧 upsert（时钟 9500 < 10000）必须被拒绝，别名保持停用。
        desk.publish({'expected_cursor': 2, 'effective': 10500, 'patch': {'alias_changes': [
            {'id': 'hot-bowl', 'action': 'upsert', 'at': 9500,
             'record': alias('hot-bowl', 'hot bowl', ['meal-a'], at=9500)}]}})
        receipt = self.decide_request(desk, actor, 'hot bowl', at=10500)
        self.assertNotIn('meal-a', {item['id'] for item in receipt['items']})
        self.assertEqual(receipt['status'], 'manual-review')

    def test_stale_alias_delta_is_quarantined(self):
        current = {'aliases': [], 'alias_clocks': {}}
        first = merge_aliases(current, {'alias_changes': [
            {'id': 'hot-bowl', 'action': 'upsert', 'at': 10000,
             'record': alias('hot-bowl', 'hot bowl', ['meal-a'], at=10000)}]}, effective=10000)
        rows, clocks, warnings = first
        self.assertEqual(warnings, [])
        state = {'aliases': rows, 'alias_clocks': clocks}
        _rows, _clocks, warnings = merge_aliases(state, {'alias_changes': [
            {'id': 'hot-bowl', 'action': 'upsert', 'at': 9900,
             'record': alias('hot-bowl', 'hot bowl', ['meal-a'], at=9900)}]}, effective=10100)
        self.assertTrue(any('stale' in note for note in warnings))

    def test_alias_outside_effective_window_does_not_match(self):
        # 别名 13000 才生效；标签与别称无共同词，词面检索不会误召回。
        future = [alias('future-bowl', 'future bowl', ['meal-a'], begin=13000, until=30000)]
        desk, actor, clock = self.build_desk(future)
        _q, _f, _s, _adm, _den, early = self.pipeline(desk, actor, 'future bowl')
        self.assertFalse(any('alias-match' in offer.counter_routes for offer in early))
        # 用生效后的只读视图验证别名路由打开。
        frame, _ = desk.store.frame(13500)
        body = {'text': 'future bowl', 'context': {'channel': 'pickup'}, 'limit': 4, 'at': 13500}
        query = prepare(body, actor, frame, 13500)
        source = resolve(frame, query)
        admitted, _ = filter_records(query, source, frame)
        offers = retrieve(query, source, admitted, frame)
        by_key = {offer.record.key: offer for offer in offers}
        self.assertIn('meal-a', by_key)
        self.assertIn('alias-match', by_key['meal-a'].counter_routes)

    def test_full_and_delta_alias_publication_cannot_mix(self):
        with self.assertRaisesRegex(InputError, 'replacement or delta for aliases'):
            merge_aliases({}, {'aliases': [alias('x', 'x bowl', ['meal-a'])],
                               'alias_changes': [{'id': 'x', 'action': 'withdraw', 'at': 1}]})

    def test_invalid_alias_rows_are_rejected(self):
        _rows, _clocks, warnings = merge_aliases({}, {'aliases': [
            {'id': '', 'name': 'broken', 'targets': ['meal-a']},
            {'id': 'ok', 'name': 'good bowl', 'targets': []},
        ]})
        self.assertEqual(len(warnings), 2)


class TestAliasAuthorization(AliasFixtureBase, CaseData):
    def setUp(self):
        # “special spoon” 指一道专供菜（仅 care-line 角色可见）和一道普通菜。
        self.aliases = [alias('spoon', 'special spoon', ['meal-c', 'meal-d'])]
        self.desk, self.member, self.clock = self.build_desk(
            self.aliases, roles=('membership',), operator=False)
        self.operator = VoucherClerk('care-worker', frozenset(('care-line',)), operator=True)

    def test_member_alias_search_never_exposes_restricted_target(self):
        receipt = self.decide_request(self.desk, self.member, 'special spoon')
        ids = {item['id'] for item in receipt['items']}
        self.assertIn('meal-c', ids)
        self.assertNotIn('meal-d', ids)
        # 匹配理由里同样不出现专供菜。
        query, frame, source, _admitted, _den, offers = self.pipeline(
            self.desk, self.member, 'special spoon')
        self.assertTrue(all(offer.record.key != 'meal-d' for offer in offers))
        self.assertTrue(all('meal-d' not in str(offer.handoff_basis) for offer in offers))

    def test_alias_route_respects_record_roles_in_statistics(self):
        query, frame, source, _admitted, _den, offers = self.pipeline(
            self.desk, self.member, 'special spoon')
        self.assertNotIn('meal-d', {offer.record.key for offer in offers})
        # 有权限的角色可以看到专供菜。
        privileged = self.decide_request(self.desk, self.operator, 'special spoon')
        self.assertIn('meal-d', {item['id'] for item in privileged['items']})

    def test_alias_itself_can_be_role_limited(self):
        desk, member, clock = self.build_desk(
            [alias('care-word', 'care word', ['meal-a'], roles=['care-line'])],
            roles=('membership',), operator=False)
        frame, _ = desk.store.frame(clock)
        index = AliasIndex.build(frame, clock, member)
        self.assertEqual(index.matching(('care', 'word')), ())
        worker = VoucherClerk('w', frozenset(('care-line',)))
        self.assertEqual(
            [a.key for a in AliasIndex.build(frame, clock, worker).matching(('care', 'word'))],
            ['care-word'])


class TestAliasAvoidance(AliasFixtureBase, CaseData):
    def setUp(self):
        self.aliases = [alias('hot-bowl', 'hot bowl', ['meal-a', 'meal-b'])]
        self.desk, self.actor, self.clock = self.build_desk(self.aliases)

    def test_avoid_alias_removes_every_target_from_guidance(self):
        context = {'channel': 'pickup', 'avoid_aliases': ['hot bowl']}
        receipt = self.decide_request(self.desk, self.actor, 'hot bowl', context=context)
        ids = {item['id'] for item in receipt['items']}
        self.assertNotIn('meal-a', ids)
        self.assertNotIn('meal-b', ids)
        query, frame, source, admitted, denials, offers = self.pipeline(
            self.desk, self.actor, 'hot bowl', context=context)
        self.assertEqual(denials.get('avoided-alias', 0), 2)

    def test_avoid_by_alias_id_works_the_same(self):
        context = {'channel': 'pickup', 'avoid_aliases': ['hot-bowl']}
        receipt = self.decide_request(self.desk, self.actor, 'bowl', context=context)
        ids = {item['id'] for item in receipt['items']}
        self.assertNotIn('meal-a', ids)
        self.assertNotIn('meal-b', ids)

    def test_avoidance_uses_live_aliases_only(self):
        desk, actor, clock = self.build_desk([alias('hot-bowl', 'hot bowl', ['meal-a'])])
        desk.publish({'expected_cursor': 1, 'effective': 10000, 'patch': {'alias_changes': [
            {'id': 'hot-bowl', 'action': 'withdraw', 'at': 10000}]}})
        # 别名已停用，回避词不再产生约束，meal-a 可正常被词面召回。
        context = {'channel': 'pickup', 'avoid_aliases': ['hot bowl']}
        receipt = self.decide_request(desk, actor, 'porridge', context=context, at=10500)
        self.assertIn('meal-a', {item['id'] for item in receipt['items']})
        # 控制对照：别名生效时，同一回避词会拦住 meal-a。
        live_desk, live_actor, _ = self.build_desk([alias('hot-bowl', 'hot bowl', ['meal-a'])])
        blocked = self.decide_request(live_desk, live_actor, 'porridge', context=context, at=10500)
        self.assertNotIn('meal-a', {item['id'] for item in blocked['items']})


class TestAliasPublishing(AliasFixtureBase, CaseData):
    def test_delta_after_activation_is_refused_without_data_change(self):
        desk, actor, clock = self.build_desk([alias('hot-bowl', 'hot bowl', ['meal-a'])])
        # 事件时钟晚于发布生效时刻，应被隔离且不改动数据。
        result = desk.publish({'expected_cursor': 1, 'effective': 10000, 'patch': {
            'alias_changes': [{'id': 'hot-bowl', 'action': 'withdraw', 'at': 10001}]}})
        self.assertTrue(result['quarantined']['total'] >= 1)
        receipt = self.decide_request(desk, actor, 'hot bowl', at=10100)
        self.assertIn('meal-a', {item['id'] for item in receipt['items']})

    def test_rollback_restores_alias_view(self):
        desk, actor, clock = self.build_desk([alias('hot-bowl', 'hot bowl', ['meal-a'])])
        before = self.decide_request(desk, actor, 'hot bowl')
        revision = desk.publish({'expected_cursor': 1, 'effective': 10000, 'patch': {
            'alias_changes': [{'id': 'hot-bowl', 'action': 'withdraw', 'at': 10000}]}})
        withdrawn = self.decide_request(desk, actor, 'hot bowl', at=10100)
        self.assertNotIn('meal-a', {item['id'] for item in withdrawn['items']})
        desk.rollback({'expected_cursor': revision['cursor'], 'effective': 10100,
                       'generation': 1})
        restored = self.decide_request(desk, actor, 'hot bowl', at=10100)
        self.assertEqual({item['id'] for item in restored['items']},
                         {item['id'] for item in before['items']})

    def test_unknown_publication_field_still_rejected(self):
        with self.assertRaisesRegex(InputError, 'unknown publication fields'):
            self.desk.publish({'expected_cursor': 1, 'effective': 10000,
                               'patch': {'alias_rogue': []}})
