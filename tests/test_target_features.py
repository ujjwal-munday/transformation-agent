"""Behaviour specific to this repository that must survive syncing with the upstream agent."""
import os
import re
import subprocess
import sys
import httpx
import pytest
from sqlalchemy import select
from app.core.config_file import apply_config_file, parse_config_yaml
from app.core.observability import request_route
from app.core.runtime_settings import RuntimeSettings
from app.knowledge.db_models import KnowledgeItemModel
from app.transformations import local_model
from app.transformations.runtime_client import FreeMarkerRuntimeClient
from test_generation_acceptance import client

API = '/transformation-agent/api/v2/transformations/'


def call(client, operation, body):
    response = client.post(API + operation, json=body)
    assert response.status_code in (200, 201), response.text
    return response.json()['data']


def test_config_file_fills_only_missing_values(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('A: "file"\nB: "file"\nURL: "https://example.test:8443/x"\n', encoding='utf-8')
    environ = {'A': 'environment', 'B': ' '}
    apply_config_file(environ, path)
    assert environ == {'A': 'environment', 'B': 'file', 'URL': 'https://example.test:8443/x'}
    with pytest.raises(ValueError):
        parse_config_yaml('parent:\n  child: 1')


def test_bad_socket_is_retried_once(monkeypatch):
    calls = []
    def post(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ConnectError('[Errno 9] Bad file descriptor')
        return httpx.Response(200, json={'st': True, 'data': '{}'}, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx, 'post', post)
    runtime = FreeMarkerRuntimeClient(settings=RuntimeSettings(base_url='https://java.example.test'))
    assert runtime.execute('x', {}, 'REQUEST')['success'] and len(calls) == 2


@pytest.mark.parametrize('action', ['model/generate', 'documents', 'presets', 'onboard', 'generate'])
def test_every_route_is_named_in_logs(action):
    assert request_route(API + action) == '/api/v2/transformations/' + action
    assert request_route('/transformation-agent/secret-value') == 'unmatched'


def test_model_files_are_found_in_this_layout():
    assert (local_model.ROOT / 'model-runs' / local_model.RUN / local_model.CHECKPOINT).is_file()
    assert (local_model.BACKEND / 'scripts' / 'local_model_worker.py').is_file()


def test_model_generate_maps_failures(client, monkeypatch):
    body = {'source': {'amount': 1}, 'target': 'total'}
    monkeypatch.setattr(local_model, 'generate_checked', lambda *a: {'template': 'x'})
    assert call(client, 'model/generate', body)['template'] == 'x'
    for error, status in ((ValueError, 422), (BlockingIOError, 429), (RuntimeError, 503)):
        def fail(*a, error=error):
            raise error('no')
        monkeypatch.setattr(local_model, 'generate_checked', fail)
        assert client.post(API + 'model/generate', json=body).status_code == status


def test_fields_are_matched_like_the_source_agent(client):
    """Names that only share a concept are left for review, not guessed."""
    data = call(client, 'generate', {'direction': 'REQUEST', 'source': {'payload': {'fee': 5, 'mobile_number': '1'}},
        'target': {'payload': {'balance': 0, 'msisdn': ''}}})
    assert {row['target_field']: row['source_field'] for row in data['mappings']} == {'balance': '', 'msisdn': 'mobile_number'}
    assert data['unmapped_fields'] == ['balance']


def stored(client, **filters):
    from app.database.session import get_db
    from app.main import app
    return app.state.integration_api.dependency_overrides[get_db]().query(KnowledgeItemModel).filter_by(**filters)


def test_one_direction_lesson_from_the_old_storage_does_not_leak(client):
    """Earlier versions of this repository stored rows keyed field:<direction>:<formats>:<target>."""
    body = {'source': {'payload': {'first': 'a', 'second': 'b'}}, 'target': {'payload': {'zzz': ''}}}
    rows = stored(client)
    user_id = stored(client).session.execute(select(KnowledgeItemModel.metadata.tables['users'].c.id)).scalar()
    def lesson(key):
        rows.session.add(KnowledgeItemModel(knowledge_type='FIELD_MAPPING', key=key, value={'target_field': 'zzz', 'source_field': 'second'},
            confidence=.99, scope='USER', user_id=user_id, source='user-feedback', metadata_json={}))
        rows.session.commit()
    def mapped(direction):
        return call(client, 'generate', {**body, 'direction': direction, 'use_learned': True})['mappings'][0]['source_field']
    lesson('field:REQUEST:JSON:JSON:zzz')
    assert mapped('RESPONSE') == ''
    lesson('zzz')
    assert mapped('RESPONSE') == 'second'


def test_repeated_generation_keeps_one_candidate_row(client):
    body = {'direction': 'REQUEST', 'source': {'payload': {'amount': 1}}, 'target': {'payload': {'amount': 0}}}
    first, second = call(client, 'generate', body), call(client, 'generate', body)
    assert first['learning_id'] == second['learning_id']
    assert stored(client, source='generated-candidate').count() == 1


def run_with_config_file(tmp_path, *command):
    """Like the UAT container: image defaults plus a mounted config.yaml, and no other settings."""
    root = local_model.BACKEND
    presets = dict(re.findall(r'^\s+(?:ENV )?([A-Z_]+)=(\S+)', (root / 'Dockerfile').read_text(encoding='utf-8'), re.M))
    values = {'AUTH_MODE': 'ingress', 'INGRESS_CHANNEL_NAME': 'TEST', 'INGRESS_SERVICE_ID': 'TEST', 'INGRESS_SHARED_SUBJECT': 'shared',
              'LOG_LEVEL': 'ERROR', 'CORS_ORIGINS': 'https://ui.example.test', 'JAVA_RUNTIME_URL': 'https://uat.example.test',
              'JAVA_RUNTIME_TLS_VERIFY': 'false', 'DATABASE_URL': 'sqlite:///' + (tmp_path / 'uat.sqlite').as_posix()}
    path = tmp_path / 'config.yaml'
    path.write_text(''.join(f'{key}: "{value}"\n' for key, value in values.items()), encoding='utf-8')
    environ = {key: value for key, value in os.environ.items() if key not in values} | presets | {'CONFIG_FILE': str(path)}
    result = subprocess.run([sys.executable, *command], cwd=root, env=environ, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip()


def test_uat_runs_from_config_file_alone(tmp_path):
    run_with_config_file(tmp_path, '-m', 'alembic', 'upgrade', 'head')
    assert (tmp_path / 'uat.sqlite').stat().st_size
    code = ('import os, app.main; from app.core.observability import logger; from app.core.runtime_settings import RuntimeSettings as S; '
            's = S.from_environment(); print(os.environ["AUTH_MODE"], logger.level, s.base_url, s.tls_verify)')
    assert run_with_config_file(tmp_path, '-c', code) == 'ingress 40 https://uat.example.test False'
