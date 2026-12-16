"""The organisation's standard API formats: starting examples plus the owner's saved versions."""
import copy
import json
import re
from fastapi import HTTPException
from lxml import etree
from sqlalchemy import select
from app.core.observability import traced
from app.knowledge.db_models import KnowledgeItemModel as Item
from app.transformations.source_presets import PRESETS, preset_payload
from app.transformations.workbench import leaves, normalize, path_name

KIND = 'STANDARD_API'
BUILT_IN = {
    'LookupDetails': ('Customer details', 'account validation|validation|validate|lookup|look up|enquiry|inquiry|customer|account detail|bill detail|fetch bill|get bill|balance|name check|verify'),
    'ProcessTxn': ('Process transaction', 'payment|process|pay bill|pay|purchase|vend|post|transaction|topup|top up|recharge|advice|notify'),
    'TxnStatus': ('Transaction status', 'payment status|status|query transaction|check transaction|transaction enquiry|transaction inquiry|reconcil'),
    'CreateAccount': ('Create account', 'create account|create customer|register|registration|onboard|open account'),
    'AccountStatus': ('Account status', 'account status|customer status'),
}


# Example formats with realistic values. Replace them with the organisation's real contracts in the UI.
FORMATS = {
    'LookupDetails': ({'transactionId': 'TXN1000000001', 'channel': 'USSD', 'billerCode': 'DEMO_BILLER', 'customer': {'msisdn': '254700000000', 'accountNumber': '1234567890'}},
                      {'status': 'SUCCESS', 'code': '200', 'message': 'Success', 'customer': {'name': 'Demo Customer', 'accountNumber': '1234567890'}, 'amountDue': 100.5}),
    'ProcessTxn': ({'transactionId': 'TXN1000000001', 'channel': 'USSD', 'billerCode': 'DEMO_BILLER', 'customer': {'name': 'Demo Customer', 'msisdn': '254700000000', 'accountNumber': '1234567890'}, 'payment': {'amount': 100.5, 'currency': 'KES'}},
                   {'status': 'SUCCESS', 'code': '200', 'message': 'Success', 'partnerReference': 'REF0001', 'token': ''}),
    'TxnStatus': ({'transactionId': 'TXN1000000001', 'billerCode': 'DEMO_BILLER'},
                  {'status': 'SUCCESS', 'code': '200', 'message': 'Success', 'transactionStatus': 'COMPLETED', 'partnerReference': 'REF0001'}),
    'CreateAccount': (preset_payload('CreateAccount'), {'status': 'SUCCESS', 'code': '200', 'message': 'Success', 'accountNumber': '1234567890'}),
    'AccountStatus': (preset_payload('AccountStatus'), {'status': 'SUCCESS', 'code': '200', 'message': 'Success', 'accountStatus': 'ACTIVE'}),
}


def built_in():
    return {key: {'id': key, 'name': name, 'keywords': words, 'custom': False,
                  'request': copy.deepcopy(FORMATS[key][0]), 'response': copy.deepcopy(FORMATS[key][1]),
                  'status': {'field': 'status', 'success': 'SUCCESS', 'failure': 'FAILED'}} for key, (name, words) in BUILT_IN.items()}


def rows(user, db):
    return db.scalars(select(Item).where(Item.user_id == user.id, Item.knowledge_type == KIND).order_by(Item.id)).all()


@traced('app.services.presets.all_presets', level=20)
def all_presets(user, db):
    found = built_in()
    for row in rows(user, db):
        found[row.key] = {**row.value, 'id': row.key, 'custom': True}
    return found


@traced('app.services.presets.listing', level=20)
def listing(user, db):
    return {'success': True, 'data': {'presets': list(all_presets(user, db).values())}}


def check(payload, side):
    fmt = 'XML' if isinstance(payload, str) and payload.lstrip().startswith('<') else 'JSON'
    try:
        fields = {path_name(path) for path, _ in leaves(normalize(payload, fmt))}
    except (ValueError, TypeError, RecursionError, etree.XMLSyntaxError) as exc:
        raise HTTPException(422, f'The {side} is not a valid JSON object or XML document.') from exc
    if not fields:
        raise HTTPException(422, f'The {side} has no fields.')
    return (json.loads(payload) if isinstance(payload, str) and fmt == 'JSON' else payload), fields


@traced('app.services.presets.save', level=20)
def save(request, user, db):
    if request.action == 'delete':
        row = next((r for r in rows(user, db) if r.key == request.id), None)
        if row is None:
            raise HTTPException(404, 'There is no saved version of this API to remove.')
        db.delete(row)
        db.commit()
        return listing(user, db)
    key = request.id or re.sub(r'[^A-Za-z0-9]+', '-', request.name).strip('-')[:60]
    if not key:
        raise HTTPException(422, 'Give this API a name.')
    existing = rows(user, db)
    row = next((r for r in existing if r.key == key), None)
    if not request.id and (row or key in BUILT_IN):
        raise HTTPException(409, 'An API with this name already exists.')
    if row is None and len(existing) >= 100:
        raise HTTPException(422, 'At most 100 standard APIs can be saved.')
    sent, _ = check(request.request, 'request')
    returned, fields = check(request.response, 'response')
    status = request.status.model_dump() if request.status and request.status.field else None
    if status and status['field'] not in fields:
        raise HTTPException(422, f"The status field “{status['field']}” is not in the response.")
    previous = all_presets(user, db).get(key, {})
    value = {'name': request.name.strip(), 'keywords': request.keywords if request.keywords is not None else previous.get('keywords', ''),
             'request': sent, 'response': returned, 'status': status}
    if row:
        row.value = value
    else:
        db.add(Item(knowledge_type=KIND, key=key, value=value, confidence=1.0, scope='USER', user_id=user.id, source='standard-api', metadata_json={}))
    db.commit()
    return listing(user, db)


def suggest(name, presets):
    """Most specific keyword wins; saved formats win ties. None when nothing matches."""
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', name).lower().replace('_', ' ').replace('-', ' ')
    best = None
    for preset in presets.values():
        words = [w.strip() for w in re.split(r'[|,]', preset.get('keywords') or '') if w.strip()] + [preset['name'].lower()]
        hits = [w for w in words if re.search(r'\b' + (re.escape(w) if not re.fullmatch(r'[a-z ?]+', w) else w), text)]
        if hits:
            rank = (max(len(h) for h in hits), len(hits), preset['custom'])
            if best is None or rank > best[0]:
                best = (rank, preset['id'])
    return best[1] if best else None


def suggest_by_fields(payload, fmt, presets, model):
    """When the title says nothing, the API whose request covers clearly more of the partner's fields."""
    from app.transformations import billing_terms
    try:
        targets = [path for path, _ in leaves(normalize(payload, fmt))][:60]
    except (ValueError, TypeError, etree.XMLSyntaxError):
        return None
    scores = []
    for preset in presets.values():
        try:
            own = 'XML' if isinstance(preset['request'], str) else 'JSON'
            pool = {path_name(path): path for path, _ in leaves(normalize(preset['request'], own))}
        except (ValueError, TypeError, etree.XMLSyntaxError):
            continue
        scores.append((len({found[0] if isinstance(found, tuple) else found for target in targets
                            if (found := model.best(target, pool) or billing_terms.suggest(target, pool))}), preset['id']))
    scores.sort(reverse=True)
    return scores[0][1] if scores and scores[0][0] >= 2 and (len(scores) == 1 or scores[0][0] > scores[1][0]) else None


def copy_of(preset, side):
    return copy.deepcopy(preset[side])
