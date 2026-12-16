"""The agent's own field-matching model, trained only on approved mappings.

A logistic regression over word pairs (“acct” with “account”) and name similarity.
It is rebuilt from the approvals in the database, so every instance is up to date
as soon as a mapping is approved, replaced approvals stop counting, and there are
no weight files, GPU jobs or third-party services. It ranks fields; it does not
write templates.
"""
import hashlib
import math
import random
import re
from difflib import SequenceMatcher

EPOCHS, RATE, DECAY = 14, .35, .0004
MIN_PROBABILITY, MIN_MARGIN = .62, .3


def words(part):
    part = re.sub(r'^\{[^}]*\}', '', str(part))
    part = re.sub(r'([a-z0-9])([A-Z])|([A-Z]+)(?=[A-Z][a-z])', r'\1\3 \2', part)
    found = [w.lower() for w in re.findall(r'[A-Za-z]+|\d+', part)]
    return [w[:-1] if len(w) > 3 and w.endswith('s') and not w.endswith('ss') else w for w in found]


def split(path):
    """Business names only: no namespaces, list positions or document plumbing."""
    if isinstance(path, str):
        path = re.sub(r'\{[^}]*\}', '', path).split('.')
    parts = [str(p) for p in path if not isinstance(p, int) and str(p) not in ('*', '0')]
    return parts or [str(path[-1])]


def features(target, source):
    target, source = split(target), split(source)
    left, right = words(target[-1]), words(source[-1])
    result = {'bias': 1.0}
    for a in left:
        for b in right:
            result[f'w:{a}|{b}'] = 1.2
    whole = ''.join(left), ''.join(right)
    result['n:' + '|'.join(whole)] = .4
    for a in (words(target[-2]) if len(target) > 1 else []):
        for b in (words(source[-2]) if len(source) > 1 else ['-']) + right:
            result[f'p:{a}|{b}'] = .5
    similar = SequenceMatcher(None, *whole).ratio()
    result['same'] = 1.0 if whole[0] == whole[1] else 0.0
    result['similar'] = similar
    result[f'near:{int(similar * 5)}'] = 1.0
    shared = set(left) & set(right)
    result['shared'] = len(shared) / max(len(set(left) | set(right)), 1)
    return result


class FieldModel:
    def __init__(self, weights=None, examples=0, mappings=0, version=''):
        self.weights, self.examples, self.mappings, self.version = weights or {}, examples, mappings, version

    def score(self, target, source):
        total = sum(self.weights.get(k, 0.0) * v for k, v in features(target, source).items())
        return 1 / (1 + math.exp(-max(min(total, 30), -30)))

    def best(self, target, candidates):
        """Return (name, probability), or None unless approvals clearly support one field."""
        if not self.weights or not candidates:
            return None
        ranked = sorted(((self.score(target, path), name) for name, path in candidates.items()), reverse=True)
        probability, name = ranked[0]
        if probability < MIN_PROBABILITY or (len(ranked) > 1 and probability - ranked[1][0] < MIN_MARGIN):
            return None
        # Similar spelling alone is the rule-based matcher's job; require learned evidence.
        learned = sum(self.weights.get(k, 0.0) * v for k, v in features(target, candidates[name]).items() if k[:2] in ('w:', 'n:', 'p:'))
        return (name, probability) if learned > .5 else None


def examples_from(patterns):
    """Newest approval per payload shape; a replaced approval must not keep teaching."""
    latest = {}
    for pattern in patterns:
        latest[pattern['key']] = pattern
    rows = []
    for pattern in latest.values():
        pairs = [(t, s) for t, s in pattern['mappings'].items() if s and s[0] not in '@=']
        sources = list(dict.fromkeys([re.sub(r'\.\*', '.0', s) for s in pattern.get('sources') or [] if not s.startswith('header.')]
                                     + [s for _, s in pairs]))
        if pairs:
            rows.append((pairs, sources))
    return rows


def train(rows, version=''):
    weights, pairs, chooser = {}, [], random.Random(23)
    for mapped, sources in rows:
        for target, source in mapped:
            wrong = [s for s in sources if split(s) != split(source)]
            wrong = chooser.sample(wrong, 12) if len(wrong) > 12 else wrong
            pairs.append((features(target, source), 1.0, max(len(wrong) / 2, 1.0)))
            pairs += [(features(target, s), 0.0, 1.0) for s in wrong]
    for epoch in range(EPOCHS):
        chooser.shuffle(pairs)
        rate = RATE / (1 + epoch * .25)
        for values, answer, importance in pairs:
            total = sum(weights.get(k, 0.0) * v for k, v in values.items())
            error = (answer - 1 / (1 + math.exp(-max(min(total, 30), -30)))) * min(importance, 4)
            for key, value in values.items():
                weights[key] = weights.get(key, 0.0) * (1 - rate * DECAY) + rate * error * value
    return FieldModel(weights, len(rows), sum(len(m) for m, _ in rows), version)


def evaluate(rows):
    """Hold out every fifth approval and compare with matching by name alone."""
    if len(rows) < 5:
        return None
    from app.transformations.structure import choose
    tested = correct = baseline = 0
    held = rows[::5]
    model = train([row for i, row in enumerate(rows) if i % 5])
    for mapped, sources in held:
        pool = {s: tuple(int(p) if p.isdigit() else p for p in s.split('.')) for s in sources}
        for target, source in mapped:
            path = tuple(int(p) if p.isdigit() else p for p in target.split('.'))
            by_name, confidence, _ = choose(path, {k: (v, '') for k, v in pool.items()})
            guess = model.best(path, pool) if confidence < 1 else None
            tested += 1
            baseline += by_name == source
            correct += (guess[0] if guess else by_name) == source
    return {'tested': tested, 'correct': correct, 'correct_by_name_only': baseline, 'held_out_approvals': len(held)}


def version_of(rows):
    return hashlib.sha256(repr(rows).encode()).hexdigest()[:12]
