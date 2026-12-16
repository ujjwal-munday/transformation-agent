"""Keep the field model in step with this owner's approved mappings."""
import threading
from sqlalchemy import func, select
from app.core.observability import traced
from app.knowledge.db_models import KnowledgeItemModel as Item
from app.transformations import field_model

LIMIT = 400
_lock = threading.Lock()
_models = {}


def _approved(user_id):
    return (Item.user_id == user_id, Item.source == 'user-feedback', Item.knowledge_type == 'TRANSFORMATION_PATTERN')


def _rows(user_id, db):
    items = db.scalars(select(Item).where(*_approved(user_id)).order_by(Item.id.desc()).limit(LIMIT)).all()
    items = [i for i in reversed(items) if (i.metadata_json or {}).get('status') != 'rejected']
    items.sort(key=lambda i: ((i.metadata_json or {}).get('feedback_at') or i.created_at.isoformat(), i.id))
    return field_model.examples_from([{'key': i.key, 'mappings': i.value.get('mappings', {}),
                                       'sources': (i.metadata_json or {}).get('source_paths')} for i in items])


@traced('app.services.field_learning.current_model', level=20)
def current_model(user_id, db):
    """Rebuild only after an approval, rejection or removal; otherwise reuse the model in memory."""
    mark = tuple(db.execute(select(func.count(Item.id), func.max(Item.id), func.max(Item.updated_at)).where(*_approved(user_id))).one())
    with _lock:
        known = _models.get(user_id)
    if known and known[0] == mark:
        return known[1]
    rows = _rows(user_id, db)
    model = field_model.train(rows, field_model.version_of(rows)) if rows else field_model.FieldModel()
    with _lock:
        if len(_models) > 200:
            _models.clear()
        _models[user_id] = (mark, model)
    return model


@traced('app.services.field_learning.status', level=20)
def status(user_id, db):
    model = current_model(user_id, db)
    return {'kind': 'Own field-matching model, trained on approved mappings. No third-party model or service.',
            'version': model.version or None, 'approved_payloads': model.examples, 'learned_mappings': model.mappings,
            'check': field_model.evaluate(_rows(user_id, db)),
            'updates': 'Rebuilt automatically after every approval.'}
