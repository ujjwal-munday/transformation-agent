"""Public controllers: validate, resolve identity/session, delegate to services."""
from app.core.observability import traced as _log_traced, exception_event as _log_exception
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from app.core.auth import get_current_user
from app.database.session import get_db
from app.models.user import UserModel
from app.schemas.feedback import Feedback
from app.schemas.transformations import (
    MappingDiscoveryRequest,
    ModelGenerateRequest,
    TemplateToolsRequest,
    TransformationChatRequest,
    TransformationTestRequest,
)
from app.schemas.onboarding import DocumentRequest, OnboardRequest, PresetRequest
from app.services import onboarding, presets, transformations
from app.services.feedback import submit_feedback
from app.transformations import local_model

router = APIRouter(prefix='/api/v1/transformations', tags=['Transformations'])


@router.post('/mapping-fields')
@_log_traced('app.api.transformation_handoff.mapping_fields', level=20)
def mapping_fields(request: MappingDiscoveryRequest, user: UserModel = Depends(get_current_user)):
    from app.services.mapping_discovery import discover
    try:
        return {'success':True, 'data':discover(request)}
    except (ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(422, str(exc) if not isinstance(exc,RecursionError) else 'Payload nesting exceeds supported limits.') from exc


@router.post('/generate')
@_log_traced('app.api.transformation_handoff.generate', level=20)
def generate(request: TransformationChatRequest, user: UserModel = Depends(get_current_user),
             db: Session = Depends(get_db)):
    return transformations.transformation_chat(request, user, db)


@router.post('/test')
@_log_traced('app.api.transformation_handoff.test', level=20)
def test(request: TransformationTestRequest, user: UserModel = Depends(get_current_user),
         db: Session = Depends(get_db)):
    return transformations.test_template(request, user, db)


@router.post('/tools')
@_log_traced('app.api.transformation_handoff.tools', level=20)
def tools(request: TemplateToolsRequest, user: UserModel = Depends(get_current_user),
          db: Session = Depends(get_db)):
    return transformations.existing_template_tools(request, user, db)


@router.post('/feedback', status_code=201)
@_log_traced('app.api.transformation_handoff.feedback', level=20)
def feedback(request: Feedback, user: UserModel = Depends(get_current_user), db: Session = Depends(get_db)):
    return submit_feedback(request, user, db)


@router.get('/model')
@_log_traced('app.api.transformation_handoff.model_status', level=20)
def model_status(user: UserModel = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.feedback_retraining import status
    from app.services.field_learning import status as field_model_status
    return {'success': True, 'data': {**local_model.status(), 'retraining': status(user, db),
                                      'field_model': field_model_status(user.id, db)}}


@router.post('/model/generate')
@_log_traced('app.api.transformation_handoff.model_generate', level=20)
def model_generate(request: ModelGenerateRequest, user: UserModel = Depends(get_current_user)):
    try:
        data = local_model.generate_checked(request.source, request.target, request.target_format)
    except ValueError as exc:
        _log_exception('app.api.transformation_handoff.model_generate', handled=True)
        raise HTTPException(422, str(exc)) from exc
    except BlockingIOError as exc:
        _log_exception('app.api.transformation_handoff.model_generate', handled=True)
        raise HTTPException(429, str(exc)) from exc
    except RuntimeError as exc:
        _log_exception('app.api.transformation_handoff.model_generate', handled=True)
        raise HTTPException(503, str(exc)) from exc
    return {'success': True, 'message': 'Experimental model generated a template. Review the output before use.', 'data': data}


@router.post('/documents')
@_log_traced('app.api.transformation_handoff.documents', level=20)
def documents(request: DocumentRequest, user: UserModel = Depends(get_current_user), db: Session = Depends(get_db)):
    return onboarding.read_document(request, user, db)


@router.get('/presets')
@_log_traced('app.api.transformation_handoff.list_presets', level=20)
def list_presets(user: UserModel = Depends(get_current_user), db: Session = Depends(get_db)):
    return presets.listing(user, db)


@router.post('/presets')
@_log_traced('app.api.transformation_handoff.save_preset', level=20)
def save_preset(request: PresetRequest, user: UserModel = Depends(get_current_user), db: Session = Depends(get_db)):
    return presets.save(request, user, db)


@router.post('/onboard')
@_log_traced('app.api.transformation_handoff.onboard', level=20)
def onboard(request: OnboardRequest, user: UserModel = Depends(get_current_user), db: Session = Depends(get_db)):
    return onboarding.onboard(request, user, db)
