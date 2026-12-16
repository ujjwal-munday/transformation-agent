"""Coordinate correction capture and explicit approval; never activate weights."""
from app.core.observability import traced as _log_traced, exception_event as _log_exception
from sqlalchemy.orm import Session
from app.models.user import UserModel
from app.schemas.feedback import Feedback
from app.services import transformation_sessions as sessions


@_log_traced('app.services.feedback.submit_feedback', level=20)
def submit_feedback(request: Feedback, user: UserModel, db: Session):
    session = sessions.create(sessions.NewSession(title='Gateway transformation feedback'), user, db)['data']
    session = sessions.turn(session['id'], sessions.Turn(
        version=session['version'], action='context', context=request.context), user, db)['data']
    session = sessions.turn(session['id'], sessions.Turn(
        version=session['version'], action='template', template=request.template), user, db)['data']
    correction = sessions.submit_correction(session['id'], sessions.Correction(
        version=session['version'], revision=session['state']['current'],
        corrected_template=request.template, expected_output=request.expected_output,
        feedback=request.comment, validation_cases=request.validation_cases), user, db)['data']
    if request.approved and correction['test']['mapping_passed']:
        result = sessions.review_correction(session['id'], correction['revision'],
            sessions.CorrectionReview(version=correction['version'], decision='approved',
                                     sanitized=request.sanitized, feedback=request.comment), user, db)
        from app.services.feedback_retraining import schedule_safely
        result['data']['retraining'] = schedule_safely(user, db)
        result['data']['mapping_memory_id'] = remember_mappings(request, user, db)
        return result
    return {'success': True, 'data': correction}


def remember_mappings(request: Feedback, user: UserModel, db: Session):
    """Update the one confirmed row for this shape. A repeated approval replaces it. Weights stay unchanged."""
    from datetime import datetime, timezone
    from app.knowledge.models import KnowledgeType
    from app.knowledge.postgres_repository import PostgresKnowledgeRepository
    from app.knowledge.service import KnowledgeService
    from app.services.transformations import memory_context, pattern_key
    mappings = dict(request.context.mappings or {})
    if not mappings:
        return None
    key = pattern_key(request.context)
    from app.services.transformations import store_field_mappings
    recorded = {
        **memory_context(request.context),
        'feedback_at': datetime.now(timezone.utc).isoformat(),
        'status': 'confirmed',
    }
    KnowledgeService(PostgresKnowledgeRepository(db)).learn_from_feedback(
        KnowledgeType.TRANSFORMATION_PATTERN,
        key,
        {'mappings': mappings, 'validations': list(request.context.validations or [])},
        user.id,
        metadata=recorded,
    )
    store_field_mappings(db, user.id, recorded, mappings)
    from app.knowledge.db_models import KnowledgeItemModel
    row = db.query(KnowledgeItemModel).filter_by(user_id=user.id, source='user-feedback', key=key).order_by(KnowledgeItemModel.id.desc()).first()
    return row.id if row else None
