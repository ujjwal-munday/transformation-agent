"""Regressions for learning reuse, header mapping, namespaces, Sculpt stops and logging."""
import importlib
import io
import json
import logging
import httpx
import pytest
from fastapi.testclient import TestClient
from app.core import observability as obs
from app.core.runtime_settings import RuntimeSettings
from app.main import app, CONTEXT_PATH
from app.schemas.transformations import TransformationChatRequest
from app.transformations.runtime_client import FreeMarkerRuntimeClient, stop_message
from app.transformations.workbench import generate
from test_generation_acceptance import client

API = CONTEXT_PATH + '/api/v2/transformations/'


def mappings(**request):
    result = generate(TransformationChatRequest(**request))
    return {row['target_field']: row['source_field'] for row in result['mappings']}, result['template']


def test_headers_are_mapped_automatically():
    mapped, template = mappings(direction='REQUEST', source={'amount': 1}, headers={'channel': 'USSD'},
                                target={'amount': 0, 'channel': ''})
    assert mapped == {'amount': 'amount', 'channel': 'headers.channel'}
    assert 'body.headers.channel' in template


def test_legacy_header_path_still_works_when_explicit():
    mapped, _ = mappings(direction='REQUEST', source={'amount': 1}, headers={'channel': 'USSD'},
                         target={'channel': ''}, mappings={'channel': 'header.channel'})
    assert mapped == {'channel': 'header.channel'}


def test_header_and_payload_with_same_name_stay_ambiguous():
    mapped, _ = mappings(direction='REQUEST', source={'channel': 'A'}, headers={'channel': 'B'}, target={'channel': ''})
    assert mapped == {'channel': ''}


@pytest.mark.parametrize('source,target', [('msisdn', 'mobileNumber'), ('mobileNumber', 'msisdn'),
                                           ('transactionId', 'referenceId'), ('referenceId', 'transactionId')])
def test_aliases_work_in_both_directions(source, target):
    assert mappings(direction='RESPONSE', source={source: 'x'}, target={target: ''})[0] == {target: source}


SOAP = '<s:Envelope xmlns:s="urn:soap"><s:Body><p:Amount xmlns:p="urn:pay">5</p:Amount></s:Body></s:Envelope>'


def test_namespaced_xml_uses_valid_xpath():
    mapped, template = mappings(direction='RESPONSE', source=SOAP, target={'amount': 0})
    assert mapped == {'amount': '{urn:soap}Envelope.{urn:soap}Body.{urn:pay}Amount'}
    assert """body["*[local-name()='Body' and namespace-uri()='urn:soap']"]""" in template
    assert '{urn:' not in template


def test_whole_number_fallback_stays_whole():
    _, template = mappings(direction='RESPONSE', source={'amount': 5}, target={'amount': 0}, validations=[
        {'field': 'amount', 'type': 'min', 'value': 1, 'on_failure': 'fallback', 'fallback_value': '7'}])
    assert '${"7"}' in template


def test_stop_message_requires_the_template_own_message():
    template = '<#if x><#stop "amount: min failed (1)"></#if><#stop ("a $" + "{b}")>'
    assert stop_message(template, 'amount: min failed (1)\n\n----\nFTL stack trace') == 'amount: min failed (1)'
    assert stop_message(template, 'amount: min failed (1)') == 'amount: min failed (1)'
    assert stop_message(template, 'a ${b}') == 'a ${b}'
    assert stop_message(template, 'Failed at: #stop "amount: min failed (1)"') is None
    assert stop_message(template, 'body.amount is missing') is None


def test_sculpt_rejection_is_typed(monkeypatch):
    monkeypatch.setattr(httpx, 'post', lambda url, **k: httpx.Response(200, request=httpx.Request('POST', url),
                        json={'st': False, 'validationError': 'amount required'}))
    runtime = FreeMarkerRuntimeClient(settings=RuntimeSettings(protocol='sculpt', base_url='https://example.test'))
    result = runtime.execute('<#stop "amount required">', {})
    assert result['success'] is False
    assert (result['error_kind'], result['validation_message']) == ('validation_stop', 'amount required')
    assert 'error_kind' not in runtime.execute('<#stop "other">', {})


@pytest.mark.parametrize('path,route', [('/health', '/health'), ('/api/v2/health', '/api/v2/health'),
    ('/api/v2/transformations/mapping-fields', '/api/v2/transformations/mapping-fields'), ('/private-value', 'unmatched')])
def test_logged_route(monkeypatch, path, route):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(obs.JsonFormatter())
    monkeypatch.setattr(obs.logger, 'handlers', [handler])
    TestClient(app).get(CONTEXT_PATH + path)
    rows = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert {row['route'] for row in rows if row['event'].startswith('request.')} == {route}


def test_local_launcher_uses_service_context_path():
    assert importlib.import_module('scripts.run_local').CONTEXT_PATH == CONTEXT_PATH


def fake_runtime(monkeypatch, output):
    monkeypatch.setattr(FreeMarkerRuntimeClient, 'execute', lambda self, template, *a, **k: {
        'success': True, 'output': output(template)})


def feedback(client, mapping, **extra):
    context = {'direction': 'RESPONSE', 'source': {'payload': {'zeta': 'A'}}, 'target': {'payload': {'omega': ''}},
               'mappings': mapping}
    response = client.post(API + 'feedback', json={'context': context, 'template': '{"omega":"${body.zeta}"}',
        'expected_output': '{"omega":"A"}', 'approved': True, 'sanitized': True, **extra})
    assert response.status_code == 201, response.text
    return response.json()['data']


def reuse(client, use_learned=True):
    return client.post(API + 'generate', json={'direction': 'RESPONSE', 'source': {'zeta': 'B'},
        'target': {'omega': ''}, 'use_learned': use_learned}).json()['data']


def test_approved_feedback_is_reused_only_when_requested(client, monkeypatch):
    fake_runtime(monkeypatch, lambda template: '{"omega":"A"}')
    assert reuse(client)['learned_pattern_used'] is False
    assert feedback(client, {'omega': 'zeta'})['learning']['saved'] is True
    data = reuse(client)
    assert data['learned_pattern_used'] is True
    assert data['mappings'][0]['source_field'] == 'zeta'
    assert reuse(client, False)['mappings'][0]['source_field'] == ''


def test_mappings_that_do_not_reproduce_output_are_not_learned(client, monkeypatch):
    # The hand-edited template is right, but the context never mapped omega.
    fake_runtime(monkeypatch, lambda template: '{"omega":"A"}' if 'body.zeta' in template else '{"omega":""}')
    assert feedback(client, {})['learning']['saved'] is False
    assert reuse(client)['learned_pattern_used'] is False


def test_unapproved_feedback_is_not_learned(client, monkeypatch):
    fake_runtime(monkeypatch, lambda template: '{"omega":"A"}')
    assert 'learning' not in feedback(client, {'omega': 'zeta'}, approved=False)
    assert reuse(client)['learned_pattern_used'] is False


@pytest.mark.parametrize('token', ['abc.def', 'Bearer abc.def', 'bearer  abc.def'])
def test_bearer_prefix_is_not_duplicated(token):
    settings = RuntimeSettings.from_environment({'JAVA_RUNTIME_URL': 'https://java.example.test', 'JAVA_RUNTIME_BEARER_TOKEN': token})
    assert settings.headers() == {'Authorization': 'Bearer abc.def'}


PAID = {'direction': 'REQUEST', 'source': {'acctNo': '1', 'ccy': 'KES', 'amtPaid': 5},
        'target': {'wallet': '', 'unit': '', 'billValue': 0}}
PAID_MAPPINGS = {'wallet': 'acctNo', 'unit': 'ccy', 'billValue': 'amtPaid'}


def approve(client, context):
    template = client.post(API + 'generate', json=context).json()['data']['template']
    response = client.post(API + 'feedback', json={'context': context, 'template': template,
        'expected_output': '{}', 'approved': True, 'sanitized': True})
    assert response.status_code == 201, response.text
    return response.json()['data']['learning']['saved']


@pytest.fixture
def learned(client, monkeypatch):
    fake_runtime(monkeypatch, lambda template: '{}')
    assert approve(client, {**PAID, 'mappings': PAID_MAPPINGS,
                            'validations': [{'field': 'ccy', 'type': 'length', 'value': 3}]})
    def ask(**changes):
        data = client.post(API + 'generate', json={**PAID, 'use_learned': True, **changes}).json()['data']
        return data, {row['target_field']: row['source_field'] for row in data['mappings']}
    ask.client = client
    return ask


def test_same_shape_is_exact(learned):
    data, mapped = learned()
    assert (data['learned_match'], mapped, data['unmapped_fields']) == ('exact', PAID_MAPPINGS, [])


def test_new_target_field_keeps_learned_mappings(learned):
    data, mapped = learned(target={**PAID['target'], 'added': ''})
    assert mapped == {**PAID_MAPPINGS, 'added': ''}
    assert (data['learned_match'], data['learned_mapping_count'], data['unmapped_fields']) == ('similar', 3, ['added'])
    assert {row['confidence'] for row in data['mappings'] if row['source_field']} == {.9}


def test_missing_source_field_drops_only_its_mapping_and_rule(learned):
    data, mapped = learned(source={'acctNo': '1', 'amtPaid': 5})
    assert mapped == {**PAID_MAPPINGS, 'unit': ''}
    assert data['validations'] == []
    assert any('ccy length was not reused' in warning for warning in data['warnings'])


def test_explicit_mapping_wins_over_similar(learned):
    _, mapped = learned(target={**PAID['target'], 'added': ''}, mappings={'unit': 'acctNo', 'added': 'ccy'})
    assert mapped == {**PAID_MAPPINGS, 'unit': 'acctNo', 'added': 'ccy'}


@pytest.mark.parametrize('changes', [{'direction': 'RESPONSE'}, {'target': {'wallet': '', 'x': '', 'y': '', 'z': ''}},
                                     {'type': 'JSONTOXML', 'target': '<r><wallet/></r>'}])
def test_unrelated_payload_reuses_nothing(learned, changes):
    data, _ = learned(**changes)
    assert (data['learned_match'], data['learned_mapping_count'], data['validations']) == ('none', 0, [])


def test_approving_a_similar_payload_remembers_the_complete_set(learned):
    target = {**PAID['target'], 'added': ''}
    assert approve(learned.client, {**PAID, 'target': target, 'use_learned': True, 'mappings': {'added': 'acctNo'}})
    data, mapped = learned(target=target)
    assert (data['learned_match'], mapped) == ('exact', {**PAID_MAPPINGS, 'added': 'acctNo'})
    assert learned()[1] == PAID_MAPPINGS


def test_closest_scenario_is_chosen(learned):
    other = {'wallet': '', 'unit': '', 'p': '', 'q': ''}
    assert approve(learned.client, {**PAID, 'target': other, 'mappings': {'wallet': 'ccy', 'unit': 'ccy', 'p': 'ccy', 'q': 'ccy'}})
    assert learned(target={**PAID['target'], 'added': ''})[1]['wallet'] == 'acctNo'
    assert learned(target={**other, 'added': ''})[1]['wallet'] == 'ccy'


def test_similar_list_source_is_not_used_outside_its_list():
    request = TransformationChatRequest(direction='RESPONSE', source={'rows': [{'zz': 'a'}]}, target={'kind': ''})
    result = generate(request, {'kind': 'rows.0.zz'}, {'kind'})
    assert result['mappings'][0]['source_field'] == ''
