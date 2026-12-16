import httpx
import pytest
from app.core.runtime_settings import RuntimeSettings
from app.transformations.runtime_client import FreeMarkerRuntimeClient


@pytest.mark.parametrize('env',[
    {'JAVA_RUNTIME_URL':'file:///tmp/service'},
    {'JAVA_RUNTIME_URL':'https://user:secret@example.test'},
    {'JAVA_RUNTIME_TRANSFORM_PATH':'//other.test'},
    {'JAVA_RUNTIME_TIMEOUT_SECONDS':'NaN'},
    {'JAVA_RUNTIME_TIMEOUT_SECONDS':'0'},
    {'JAVA_RUNTIME_TIMEOUT_SECONDS':'121'},
    {'JAVA_RUNTIME_BEARER_TOKEN':'bad\r\nheader'},
    {'JAVA_RUNTIME_URL':''},
    {'JAVA_RUNTIME_PROTOCOL':'legacy'},
    {'JAVA_RUNTIME_TLS_VERIFY':'maybe'},
])
def test_invalid_configuration_rejected(env):
    valid={'JAVA_RUNTIME_URL':'https://java.example.test'}
    RuntimeSettings.from_environment(valid)
    with pytest.raises(ValueError):RuntimeSettings.from_environment({**valid,**env})


def test_execution_uses_settings_and_health_is_not_called(monkeypatch):
    settings=RuntimeSettings(base_url='https://java.example.test/service',timeout_seconds=7,bearer_token='secret-example',tls_verify=False)
    calls=[]
    def post(url,**kwargs):
        calls.append((url,kwargs))
        return httpx.Response(200,json={'st':True,'data':'{}'},request=httpx.Request('POST',url))
    monkeypatch.setattr(httpx,'post',post)
    monkeypatch.setattr(httpx,'get',lambda *a,**k:pytest.fail('Sculpt has no health endpoint.'))
    client=FreeMarkerRuntimeClient(settings=settings)
    assert client.execute('{}',{},'RESPONSE')['output']=='{}'
    assert client.health()['status']=='NOT_CHECKED'
    url,sent=calls[0]
    assert url=='https://java.example.test/service/sculpt/template/validate/v2'
    assert sent['headers']['Authorization']=='Bearer secret-example'
    assert sent['timeout']==7 and sent['verify'] is False
    assert 'secret-example' not in repr(settings)


@pytest.mark.parametrize('payload',[{},[],{'st':'true','data':'x'},{'st':True,'data':{}}])
def test_bad_upstream_contract_is_not_template_failure(monkeypatch,payload):
    monkeypatch.setattr(httpx,'post',lambda url,**kwargs:httpx.Response(200,json=payload,request=httpx.Request('POST',url)))
    with pytest.raises(httpx.HTTPStatusError) as error:
        FreeMarkerRuntimeClient(settings=RuntimeSettings(base_url='https://java.example.test')).execute('x',{})
    assert error.value.response.status_code==502


def test_factory_does_not_share_dependency_overrides(monkeypatch):
    from app.application import create_application
    monkeypatch.setenv('AUTH_MODE','gateway')
    first=create_application();second=create_application()
    assert first is not second
    assert first.state.integration_api.dependency_overrides is not second.state.integration_api.dependency_overrides
    assert not any(getattr(r,'path','').startswith('/api/v1') for r in first.routes)
