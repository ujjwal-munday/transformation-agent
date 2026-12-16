"""Conservative collection planning and business-field matching for sample payloads."""
from app.core.observability import traced as _log_traced, exception_event as _log_exception
import re
from difflib import SequenceMatcher


def local_name(value):
    """Match namespaced XML elements by their business name, not their namespace URI."""
    return re.sub(r'^\{[^}]*\}', '', str(value))


@_log_traced('app.transformations.structure.tokens', level=10)
def tokens(value):
    value = local_name(value)
    words = {w.lower().removesuffix('s') for w in re.sub(r'([a-z])([A-Z])', r'\1 \2', str(value)).replace('_', ' ').split()}
    synonyms = {'line':'item','entry':'item','record':'item','product':'item'}
    return {synonyms.get(word, word) for word in words}


@_log_traced('app.transformations.structure.collections', level=10)
def collections(value, xml=False, path=()):
    found = {}
    if isinstance(value, list):
        found[path] = path + (0,)
        if value:
            found.update(collections(value[0], xml, path + (0,)))
        return found
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = path + (key,)
            # XML can show only one item in a plural wrapper; DOM still exposes a sequence.
            if xml and path and isinstance(child, (dict,str)) and tokens(key) & tokens(path[-1]) and local_name(path[-1]).lower() != local_name(key).lower():
                found[child_path] = child_path
            found.update(collections(child, xml, child_path))
    return found


@_log_traced('app.transformations.structure.plan_loops', level=10)
def plan_loops(target, source_collections, xml=False):
    plans, warnings = {}, []
    def walk(value, path=(), parent=None):
        is_list = isinstance(value, list)
        item_path = path + (0,) if is_list else path
        prototype = value[0] if is_list and value else value
        wrapper = isinstance(value, dict) and path and any(isinstance(v, (dict,list)) and tokens(k) & tokens(path[-1]) for k,v in value.items())
        if is_list or (xml and isinstance(value, (dict,str)) and len(path) > 1 and not wrapper):
            eligible = []
            for source, source_item in source_collections.items():
                owners = [p for p, item in source_collections.items() if p != source and source[:len(item)] == item]
                owner = max(owners, key=len) if owners else None
                if owner != parent:
                    continue
                name = path[-1] if path else ''
                score = len(tokens(name) & tokens(source[-1]))
                if score:
                    eligible.append((score, source, source_item))
            eligible.sort(key=lambda x:x[0], reverse=True)
            if eligible and (len(eligible) == 1 or eligible[0][0] > eligible[1][0]):
                if is_list and not value:
                    raise ValueError(f'Target list {".".join(map(str,path))} needs one example item to define the output fields.')
                _, source, source_item = eligible[0]
                plans[item_path] = {'source':source, 'prototype':source_item, 'variable':f'row{len(plans)}'}
                parent = source
            elif eligible:
                warnings.append(f'{".".join(map(str,path))}: multiple source collections match; no loop inferred. Rename the target collection to disambiguate.')
        if is_list:
            if value:
                walk_children(prototype, item_path, parent)
        else:
            walk_children(value, path, parent)
    def walk_children(value,path,parent):
        if isinstance(value,dict):
            for key,child in value.items():
                walk(child,path+(key,),parent)
    walk(target)
    return plans, warnings


ALIASES = {
    'fullname': {'fullname','name'},
    'name': {'name','fullname'},
    'code': {'productid','productcode','code','sku'},
    'description': {'productname','description','name'},
    'price': {'unitprice','price'},
    'msisdn': {'mobilenumber','msisdn','phone','phoneNumber'.lower()},
    'customerphone': {'mobilenumber','msisdn','phone','phonenumber'},
    'amount': {'amount','amt','value','total','4'},
    'currency': {'currency','currencycode','curr','49'},
    '4': {'4','amount'},
    '49': {'49','currency'},
    'currencycode': {'currency','currencycode'},
    'method': {'paymentmethod','method'},
    'value': {'amount','value'},
    'reference': {'transactionid','reference','referenceid'},
    'id': {'customerid','subscriberid','id'},
}
# Phone and transaction-reference names are interchangeable in either direction.
for _group in ({'msisdn','mobilenumber','mobileno','phonenumber','phone','mobile'},
               {'transactionid','txnid','reference','referenceid'}):
    for _name in _group:
        ALIASES[_name] = ALIASES.get(_name, set()) | _group

# Concepts connect names that differ more than spelling. Generic words stay in ALIASES
# so one shared token cannot pull every identifier together.
CONCEPTS = {
    'money': {'amount','amt','total','totalamount','charge','fee','paymentamount','paidamount','balance',
              'price','unitprice','chargeamount','grossamount','netamount','tax','settledamount',
              'requestedamount','debitamount','creditamount','transferamount'},
    'person': {'fullname','customername','displayname','subscribername','payername','cardholdername'},
    'phone': {'msisdn','mobilenumber','phonenumber','customerphone'},
    'currency': {'currencycode','curr'},
}


@_log_traced('app.transformations.structure.canonical_name', level=10)
def canonical_name(value):
    return re.sub(r'[_\s-]+', '', local_name(value)).lower()


@_log_traced('app.transformations.structure.concept_of', level=10)
def concept_of(leaf):
    for name, words in CONCEPTS.items():
        if leaf in words:
            return name
    return None


@_log_traced('app.transformations.structure.placeholder', level=10)
def placeholder(value):
    return value is None or value == '' or value == 0 or value == 0.0


@_log_traced('app.transformations.structure.same_business_value', level=10)
def same_business_value(left, right):
    if placeholder(left) or placeholder(right) or isinstance(left, bool) or isinstance(right, bool):
        return left == right and not placeholder(left) and type(left) is type(right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, (int, float)) and isinstance(right, str) or isinstance(right, (int, float)) and isinstance(left, str):
        try:
            return float(left) == float(right)
        except (TypeError, ValueError):
            return False
    return isinstance(left, str) and isinstance(right, str) and left.strip() == right.strip()


@_log_traced('app.transformations.structure.choose', level=10)
def choose(target_path, candidates, target_value=None):
    # Names and parent context only. Equal sample values do not create a mapping. An ambiguous tie is left unmapped.
    leaf = canonical_name(target_path[-1])
    aliases = ALIASES.get(leaf, {leaf})
    target_concept = concept_of(leaf)
    scored = []
    for name, (path, value) in candidates.items():
        source_leaf = canonical_name(path[-1])
        score, kind = 0, None
        if source_leaf == leaf:
            score = 1.0
            kind = 'rename' if canonical_name(path[-1]) == leaf and str(path[-1]) != str(target_path[-1]) else 'direct'
            if len(path) > len(target_path):
                kind = 'flatten'
            elif len(path) < len(target_path):
                kind = 'nest'
        elif source_leaf in aliases:
            score, kind = .94, 'semantic'
        else:
            source_concept = concept_of(source_leaf)
            if target_concept and source_concept == target_concept:
                score, kind = .90, 'semantic'
            else:
                ratio = SequenceMatcher(None, leaf, source_leaf).ratio()
                if ratio >= .82:
                    score, kind = ratio, 'rename'
        if score and not placeholder(target_value) and same_business_value(target_value, value) and type(target_value) is not type(value):
            kind = 'format'
        if score:
            context = set().union(*(tokens(part) for part in target_path[:-1]))
            source_context = set().union(*(tokens(part) for part in path[:-1]))
            if 'subscriber' in context:
                context.add('customer')
            score += .04 * len(context & source_context)
            scored.append((score, name, kind))
    scored.sort(reverse=True)
    if not scored or (len(scored) > 1 and abs(scored[0][0] - scored[1][0]) < .02):
        return '', 0, 'No unambiguous field match'
    reasons = {
        'direct': 'Direct mapping',
        'rename': 'Rename',
        'semantic': 'Semantic mapping',
        'flatten': 'Flattened mapping',
        'nest': 'Nested mapping',
        'format': 'Formatted value',
    }
    return scored[0][1], min(scored[0][0], 1), reasons[scored[0][2]]
