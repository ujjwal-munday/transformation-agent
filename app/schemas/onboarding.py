"""Public contracts for partner documents, standard APIs and one-click onboarding."""
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class DocumentRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    filename: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1, max_length=13_400_000, description='The file, base64 encoded. At most 10 MB before encoding.')


class StatusValues(BaseModel):
    field: str = Field(default='', max_length=200)
    success: str | int | float | bool = 'SUCCESS'
    failure: str | int | float | bool = 'FAILED'


class PresetRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['save', 'delete'] = 'save'
    id: str | None = Field(default=None, max_length=60)
    name: str = Field(default='', max_length=80)
    keywords: str | None = Field(default=None, max_length=500)
    request: Any = None
    response: Any = None
    status: StatusValues | None = None


class FieldRule(BaseModel):
    path: str | None = None
    name: str = ''
    type: str | None = None
    required: bool | None = None
    length: int | None = None
    min_length: int | None = None
    max_length: int | None = None
    min: float | None = None
    max: float | None = None
    enum: list[str] | None = None


class PartnerSide(BaseModel):
    format: Literal['JSON', 'XML'] = 'JSON'
    payload: Any
    fields: list[FieldRule] = Field(default_factory=list, max_length=300)


class OnboardRequest(BaseModel):
    preset: str = Field(min_length=1, max_length=60)
    request: PartnerSide | None = None
    response: PartnerSide | None = None
    errorResponse: PartnerSide | None = None
    use_learned: bool = True
    run_tests: bool = True
