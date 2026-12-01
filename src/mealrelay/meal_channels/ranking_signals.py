from collections import defaultdict
from dataclasses import replace
from ..domain import integer, number, terms
from .contracts import Evidence, Lexicon, reciprocal


def routes(records, query, settings, alias_index=None):
    words = set(query.meal_terms)
    region = query.voucher_details.get('zone', '')
    boost = number(settings.get('lexical_scale', 1), 'lexical scale', .001, 10000)
    exact, labels, local, aliases = [], [], [], []
    visible_keys = {entry.key for entry in records}
    alias_hits = alias_index.matching(query.meal_terms) if alias_index is not None else ()
    alias_targets = alias_index.targets_for(alias_hits, visible_keys) if alias_index is not None else set()
    alias_terms = {word for alias in alias_hits for word in alias.name_terms}
    for entry in records:
        corpus = Lexicon.build(entry)
        overlap = set(corpus.labels) & words
        if overlap:
            exact.append((-boost * len(overlap), entry.key))
        marks = words & (set(corpus.attributes) | set(corpus.body))
        if marks:
            labels.append((-len(marks), entry.key))
        distance = entry.stall_details.get('distance', 0)
        if region and entry.stall_details.get('zone') == region and type(distance) in (int,float) and 0 <= distance <= 1e9:
            local.append((distance, entry.key))
        if entry.key in alias_targets:
            # 别名命中按别名数量给出稳定次序，再用餐品键打破平手。
            strength = -sum(1 for alias in alias_hits if entry.key in alias.targets)
            aliases.append((strength, entry.key))
    result = {'name-match':exact, 'attribute-match':labels, 'local-channel':local}
    if alias_index is not None:
        result['alias-match'] = aliases
    result['_alias_terms'] = sorted(alias_terms)
    return result


def search(query, source, config, alias_index=None):
    smoothing = integer(config.get('fusion_rank', 12), 'fusion rank', 1, 200)
    per_route = integer(config.get('per_channel', 20), 'per-channel cap', 1, 100)
    votes = defaultdict(dict)
    hits = routes(source.records, query, config, alias_index)
    alias_terms = set(hits.pop('_alias_terms'))
    for channel, ranking in hits.items():
        for placement, (_, key) in enumerate(sorted(ranking)[:per_route], 1):
            votes[key][channel] = placement
    by_id = {entry.key:entry for entry in source.records}
    results = []
    for key, placements in votes.items():
        score = reciprocal(placements.values(), smoothing)
        lexical = set(query.meal_terms) & Lexicon.build(by_id[key]).sentence_terms()
        handoff_basis = {'channel_ranks':placements, 'matched':sorted(lexical)}
        if 'alias-match' in placements:
            handoff_basis['alias_matched'] = sorted(alias_terms)
        offer = Evidence('reciprocal-rank', score, handoff_basis).offer(by_id[key])
        results.append(replace(offer, counter_routes=tuple(placements)))
    return results


def inspect_recall(query, source, options, alias_index=None):
    results = routes(source.records,query,options,alias_index)
    results.pop('_alias_terms', None)
    distinct = {name:{key for _,key in hits} for name,hits in results.items()}
    pairs = {}
    names = sorted(distinct)
    for index, name in enumerate(names):
        for counterpart in names[index+1:]:
            left, right = distinct[name], distinct[counterpart]
            shared = left & right
            union = left | right
            pairs[name+' / '+counterpart] = {'shared':len(shared),'agreement':len(shared)/len(union) if union else 0}
    universe = set().union(*distinct.values())
    return {'route_sizes':{key:len(value) for key,value in distinct.items()},
            'route_overlap':pairs, 'distinct_offers':len(universe)}


def inspection_depth(release, sample, alias_index=None):
    available = routes(release.records,sample,{},alias_index)
    available.pop('_alias_terms', None)
    overlap_by_card = defaultdict(int)
    for route in available.values():
        for _,key in route:
            overlap_by_card[key] += 1
    counts = {}
    for appearances in overlap_by_card.values():
        key = str(appearances)
        counts[key] = counts.get(key,0)+1
    multi = sum(value>1 for value in overlap_by_card.values())
    return {'route_agreement_histogram':counts,'multi_route_cards':multi,
            'unmatched_cards':len(release.records)-len(overlap_by_card)}
