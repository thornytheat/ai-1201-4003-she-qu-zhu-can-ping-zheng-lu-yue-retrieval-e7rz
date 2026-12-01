from collections import Counter
from dataclasses import replace
from ..domain import integer, number, terms
from .contracts import Selection


def weighted_tags(item):
    genre = set(terms(item.record.group))
    return genre | {word for tag in item.record.tags for word in terms(tag)}


def is_named(item, query, alias_words):
    """来单直接点名的菜：查询词（剔除别称叫法后）在菜名上有词面命中。

    仅靠别名召回的菜不属于点名菜，它们只能填补剩余名额，不能把点名菜挤出指引。
    别称叫法（如“hot bowl”里的 bowl）本身可能也出现在别名菜名中，必须先剔除，
    否则别名菜会被误判成点名菜。
    """
    label_words = set(terms(item.record.label))
    explicit = set(query.meal_terms) - set(alias_words)
    return bool(label_words & explicit)


def _rank_candidate(identity, candidate, query, words, selected, tune, config):
    penalty = number(config.get('similarity_penalty', .18), 'redundancy penalty', 0, 1)
    urgent_before = integer(config.get('urgent_seconds', 900), 'urgency horizon', 1, 86400)
    relevant, fresh = tune.values(candidate, query)
    overlap = max((len(words[identity] & words[used.record.key]) /
                   max(1, len(words[identity] | words[used.record.key])) for used in selected), default=0)
    wait = max(0, candidate.record.until-query.at)
    expiring = max(0, 1 - wait / urgent_before)
    utility = relevant/(1+relevant) + .2*fresh + .12*expiring - penalty*overlap
    handoff_basis = candidate.handoff_basis | {'freshness':round(fresh, 5), 'redundancy':round(overlap, 5),
                                'expires_in':wait, 'group':candidate.record.group}
    return replace(candidate, score=utility, handoff_basis=handoff_basis)


def choose(query, offers, source, tune, config):
    alias_words = {word for entry in offers
                   for word in entry.handoff_basis.get('alias_matched', ())}
    remaining = {item.record.key:item for item in offers}
    selected = []
    groups = Counter()
    categories = Counter()
    words = {item.record.key:weighted_tags(item) for item in offers}
    while remaining and len(selected) < query.limit:
        next_batch = []
        for identity, candidate in remaining.items():
            group = candidate.record.group
            if groups[group] >= tune.diversity:
                continue
            next_batch.append(_rank_candidate(identity, candidate, query, words, selected, tune, config))
        if not next_batch:
            break
        # 只要本批还有点名菜，别名-only 候选就不得参与本轮，避免把点名菜挤出指引。
        named_batch = [entry for entry in next_batch if is_named(entry, query, alias_words)]
        contenders = named_batch or next_batch
        winner = min(contenders, key=lambda item:(-item.score,item.record.key))
        groups[winner.record.group] += 1
        categories.update(words[winner.record.key])
        selected.append(winner)
        remaining.pop(winner.record.key)
    return Selection(tuple(selected), {'group_counts':dict(groups),'distinct_terms':len(categories),
                                       'unused_candidates':len(remaining)})


def decision_metrics(query, selected, tuning):
    seen = Counter(item.record.group for item in selected.ranked_counters)
    size = sum(seen.values())
    repeated = sum(n*(n-1) for n in seen.values())
    diversity = 1-repeated/(size*(size-1)) if size > 1 else 0
    urgency = [item.handoff_basis.get('expires_in', 0) for item in selected.ranked_counters]
    return {'groups':len(seen),'different_group_fraction':round(diversity,6),
            'soonest_expiry_seconds':min(urgency,default=None),'cap':tuning.diversity}




def final_policy(query, chosen):
    from dataclasses import replace

    party = query.voucher_details.get('requested',1)
    groups = {}
    vouchers = []
    for match in chosen.ranked_counters:
        counter = match.record.stall_details
        list_price = counter.get('price_cents',0)
        relief = counter.get('subsidy_cents',0)
        due = max(0,(list_price-relief)*party)
        queue = counter.get('ready_at',query.at) - query.at
        key = counter.get('counter','')
        queue_group = groups.setdefault(key,{'lowest_due':due,'longest_wait':queue,'meal_references':[]})
        queue_group['lowest_due'] = min(queue_group['lowest_due'],due)
        queue_group['longest_wait'] = max(queue_group['longest_wait'],queue)
        queue_group['meal_references'].append(match.record.key)
        op = {'meal_count':party,'price_for_party':list_price*party,'voucher_value':relief*party,
              'expected_queue_seconds':queue,'bucket':counter.get('zone','')}
        vouchers.append(replace(match,handoff_basis=match.handoff_basis | {'voucher_assessment':op}))
    return replace(chosen,ranked_counters=tuple(vouchers),meal_summary=chosen.meal_summary | {'counter_quotes':groups})
