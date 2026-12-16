"""Partner documents, standard APIs, one-click onboarding and the field model."""
import base64
import json
from pathlib import Path
import httpx
import pytest
from app.main import CONTEXT_PATH
from app.schemas.transformations import TransformationChatRequest
from app.transformations import billing_terms
from app.transformations.document_parser import find_payloads, parse_document, parse_json, read_fields
from app.transformations.field_model import evaluate, examples_from, train
from app.transformations.runtime_client import FreeMarkerRuntimeClient
from app.transformations.workbench import generate
from test_generation_acceptance import client

API = CONTEXT_PATH + '/api/v2/transformations/'
DOCUMENTS = Path(__file__).resolve().parents[1] / 'sample-data' / 'partner-documents'


def post(client, operation, body, status=200):
    response = client.post(API + operation, json=body)
    assert response.status_code == status, response.text
    return response.json()['data']


@pytest.mark.parametrize('name', ['demo-power.pdf', 'demo-power.docx', 'demo-power.xlsx', 'demo-power.postman_collection.json'])
def test_reads_every_operation(name):
    result = parse_document(name, (DOCUMENTS / name).read_bytes())
    assert [o['name'] for o in result['operations']] == ['Account Validation API', 'Bill Payment API', 'Payment Status API']
    payment = result['operations'][1]
    assert payment['method'] == 'POST'
    assert payment['request']['payload']['payer'] == {'mobileNumber': '254700000111', 'name': 'Asha Rao'}
    assert payment['response']['payload']['receiptNumber'] == 'RCP-88121'
    if 'postman' not in name:
        rules = {f['name']: f for f in payment['request']['fields']}
        assert (rules['meterNumber']['min_length'], rules['meterNumber']['max_length']) == (11, 13)
        assert rules['currency']['enum'] == ['KES', 'RWF', 'UGX']
        assert rules['payer.name']['required'] is False and rules['payer.mobileNumber']['path'] == 'payer.mobileNumber'
    if name.endswith(('pdf', 'docx')):
        assert payment['errorResponse']['payload']['responseCode'] == '51'


def test_postman_secrets_are_not_returned():
    name = 'demo-power.postman_collection.json'
    assert 'Bearer secret' not in json.dumps(parse_document(name, (DOCUMENTS / name).read_bytes()))


def test_repairs_are_limited_and_reported():
    value, repairs = parse_json('{"a": "x\n y", "b": <amount>, // note\n "c": 007,}')
    assert value == {'a': 'xy', 'b': '<amount>', 'c': '007'}
    assert len(repairs) == 5 or len(repairs) == 4
    with pytest.raises(ValueError):
        parse_json('{"a": "b" "c"}')
    assert list(find_payloads('{"a": 1'))[0][4]
    assert [p[1] for p in find_payloads('text <a><b>1</b></a> and {"x": 1} and {id}')] == ['XML', 'JSON']


def test_field_table_variants():
    rows = [['Field Name', 'Format', 'M/O/C', 'Remarks'], ['a', 'AN(20)', 'M', ''], ['b', 'N', 'O', 'Allowed values: 1, 2'], ['c', 'Date', 'C', '']]
    a, b, c = read_fields(rows)
    assert a['required'] and a['max_length'] == 20
    assert b['required'] is False and b['type'] == 'number' and b['enum'] == ['1', '2']
    assert 'required' not in c
    assert read_fields([['Version', 'Date'], ['1', 'x']]) == []


@pytest.mark.parametrize('name,content,expected', [
    ('a.pdf', b'%PDF-broken', 'damaged'), ('a.docx', b'PK\x03\x04junk', 'damaged'), ('a.doc', b'\xd0\xcf\x11\xe0x', 'Save it as'),
    ('a.txt', b'nothing here', 'No request or response'), ('a.exe', b'MZ', 'Upload a PDF')])
def test_unreadable_documents_explain_what_to_do(client, name, content, expected):
    response = client.post(API + 'documents', json={'filename': name, 'content': base64.b64encode(content).decode()})
    assert response.status_code == 422
    assert expected in response.json()['data']['detail']


def test_document_endpoint_suggests_standard_apis(client):
    data = post(client, 'documents', {'filename': 'demo-power.pdf', 'content': base64.b64encode((DOCUMENTS / 'demo-power.pdf').read_bytes()).decode()})
    assert [o['preset'] for o in data['operations']] == ['LookupDetails', 'ProcessTxn', 'TxnStatus']


def test_presets_can_be_replaced_added_and_removed(client):
    saved = {'id': 'ProcessTxn', 'name': 'Process transaction', 'request': '{"ref": "1"}', 'response': {'st': 'OK'},
             'status': {'field': 'st', 'success': 'OK', 'failure': 'KO'}}
    presets = {p['id']: p for p in post(client, 'presets', saved)['presets']}
    assert presets['ProcessTxn']['request'] == {'ref': '1'} and presets['ProcessTxn']['custom']
    post(client, 'presets', {'name': 'Process refund', 'request': {'a': 1}, 'response': {'b': 1}})
    assert client.post(API + 'presets', json={'name': 'Process refund', 'request': {'a': 1}, 'response': {'b': 1}}).status_code == 409
    assert client.post(API + 'presets', json={**saved, 'status': {'field': 'nope'}}).status_code == 422
    assert client.post(API + 'presets', json={**saved, 'request': '{bad'}).status_code == 422
    presets = {p['id']: p for p in post(client, 'presets', {'action': 'delete', 'id': 'ProcessTxn'})['presets']}
    assert presets['ProcessTxn']['custom'] is False and presets['Process-refund']['custom']


def operation(name='demo-power.pdf', index=1):
    item = parse_document(name, (DOCUMENTS / name).read_bytes())['operations'][index]
    return {k: item[k] for k in ('request', 'response', 'errorResponse') if item[k]}


def test_onboarding_builds_both_directions_without_a_renderer(client, monkeypatch):
    def down(*a, **k):
        raise httpx.ConnectError('down')
    monkeypatch.setattr(FreeMarkerRuntimeClient, 'execute', down)
    data = post(client, 'onboard', {'preset': 'ProcessTxn', **operation()})
    sent = data['request']
    assert {r['target_field']: r['source_field'] for r in sent['result']['mappings']} == {
        'transactionReference': 'transactionId', 'meterNumber': 'customer.accountNumber', 'amount': 'payment.amount',
        'currency': 'payment.currency', 'payer.mobileNumber': 'customer.msisdn', 'payer.name': 'customer.name'}
    assert sent['source']['customer']['accountNumber'] == '04128837465'
    assert sent['result']['unmapped_fields'] == [] and sent['tests'] == [] and 'unavailable' in sent['test_problem']
    rules = {(r['field'], r['type']): r for r in sent['result']['validations']}
    assert rules[('customer.accountNumber', 'max_length')]['value'] == 13
    assert rules[('customer.name', 'required')]['on_failure'] == 'fallback'
    condition = data['response']['result']['conditions'][0]
    assert condition == {'target': 'status', 'branches': [{'field': 'responseCode', 'operator': 'eq', 'value': '00', 'then': 'SUCCESS'}], 'else': 'FAILED'}


def test_fixed_values_are_typed_and_learned():
    request = TransformationChatRequest(direction='REQUEST', source={'a': 'x'}, target={'channel': 'WEB', 'n': 1, 'b': True, 'name': ''},
                                        mappings={'channel': '=USSD ${x}', 'n': '=7', 'b': '=false', 'name': '='})
    result = generate(request)
    template = result['template'].split('\n')[-1]
    assert [r['reason'] for r in result['mappings']] == ['Fixed value'] * 4
    assert '"WEB"' not in result['template'] and '"7"' in result['template'] and '"false"' in result['template'], template
    with pytest.raises(ValueError, match='must be a number'):
        generate(request.model_copy(update={'mappings': {'n': '=many'}}))


def test_billing_terms_prefer_the_specific_name_and_never_guess_between_equals():
    path = lambda text: tuple(text.split('.'))
    pool = {p: path(p) for p in ('transactionId', 'payment.reference', 'customer.accountNumber', 'customer.name')}
    assert billing_terms.suggest(path('requestId'), pool) == 'transactionId'
    assert billing_terms.suggest(path('meterNumber'), pool) == 'customer.accountNumber'
    assert billing_terms.suggest(path('payer.name'), pool) == 'customer.name'
    assert billing_terms.suggest(path('colour'), pool) is None
    assert billing_terms.suggest(path('x'), {'a.msisdn': path('a.msisdn'), 'b.msisdn': path('b.msisdn')}) is None


SOURCES = ['transactionId', 'customer.msisdn', 'customer.accountNumber', 'payment.amount', 'zoneCode', 'planCode']


def test_model_learns_names_and_applies_them_to_other_payloads():
    rows = examples_from([{'key': str(i), 'sources': SOURCES, 'mappings': m} for i, m in enumerate([
        {'distrito': 'zoneCode', 'paquete': 'planCode'}, {'body.distrito': 'zoneCode'}, {'x.paqueteId': 'planCode'}])])
    model = train(rows)
    pool = {s: tuple(s.split('.')) for s in SOURCES}
    assert model.best(('data', 'distritoCodigo'), pool)[0] == 'zoneCode'
    assert model.best(('paquete',), pool)[0] == 'planCode'
    assert model.best(('colour',), pool) is None
    assert train(rows).weights == model.weights


def test_replaced_approval_stops_teaching():
    old = {'key': 'same', 'sources': SOURCES, 'mappings': {'distrito': 'planCode'}}
    new = {'key': 'same', 'sources': SOURCES, 'mappings': {'distrito': 'zoneCode'}}
    model = train(examples_from([old, new]))
    assert model.best(('distrito',), {s: tuple(s.split('.')) for s in SOURCES})[0] == 'zoneCode'


def test_evaluation_needs_enough_approvals():
    row = lambda i: {'key': str(i), 'sources': SOURCES, 'mappings': {f'distrito{i}': 'zoneCode'}}
    assert evaluate(examples_from([row(i) for i in range(4)])) is None
    result = evaluate(examples_from([row(i) for i in range(10)]))
    assert result['correct'] == result['tested'] == 2 and result['correct_by_name_only'] == 0


def approve(client, context, output):
    template = post(client, 'generate', context)['template']
    return post(client, 'feedback', {'context': context, 'template': template, 'expected_output': output, 'approved': True, 'sanitized': True}, 201)


def test_approval_updates_the_model_for_a_different_partner(client, monkeypatch):
    monkeypatch.setattr(FreeMarkerRuntimeClient, 'execute', lambda self, *a, **k: {'success': True, 'output': '{}'})
    source = {'transactionId': '1', 'zoneCode': 'Z', 'planCode': 'P'}
    other = {'direction': 'REQUEST', 'source': source, 'target': {'a': '', 'b': '', 'c': '', 'wrapper': {'distrito': ''}}, 'use_learned': True}
    before = post(client, 'generate', other)
    assert before['model_mapping_count'] == 0
    assert approve(client, {'direction': 'REQUEST', 'source': source, 'target': {'distrito': '', 'paquete': ''},
                            'mappings': {'distrito': 'zoneCode', 'paquete': 'planCode'}}, '{}')['learning']['saved']
    after = post(client, 'generate', other)
    assert after['learned_match'] == 'none' and after['model_mapping_count'] == 1
    row = next(r for r in after['mappings'] if r['target_field'] == 'wrapper.distrito')
    assert row['source_field'] == 'zoneCode' and row['confidence'] < .95
    status = client.get(API + 'model').json()['data']['field_model']
    assert status['learned_mappings'] == 2 and status['approved_payloads'] == 1


def test_conditions_filters_and_fixed_values_are_remembered(client, monkeypatch):
    monkeypatch.setattr(FreeMarkerRuntimeClient, 'execute', lambda self, *a, **k: {'success': True, 'output': '{}'})
    context = {'direction': 'RESPONSE', 'source': {'code': '0', 'rows': [{'q': 1}]}, 'target': {'state': '', 'fixed': '', 'rows': [{'q': 0}]},
               'mappings': {'fixed': '=ABC'}, 'filters': [{'field': 'rows.0.q', 'mode': 'include', 'operator': 'gte', 'values': [1]}],
               'conditions': [{'target': 'state', 'branches': [{'field': 'code', 'operator': 'eq', 'value': '0', 'then': 'OK'}], 'else': 'KO'}]}
    assert approve(client, context, '{}')['learning']['saved']
    again = post(client, 'generate', {k: context[k] for k in ('direction', 'source', 'target')} | {'use_learned': True})
    assert again['conditions'] == context['conditions'] and again['filters'] == context['filters'] and again['unmapped_fields'] == []
    changed = post(client, 'generate', {k: context[k] for k in ('direction', 'source', 'target')} | {'use_learned': True, 'mappings': {'state': 'code'}})
    assert changed['conditions'] == []


def test_standard_api_can_be_suggested_from_fields_alone(client):
    def suggested(payload):
        text = f'# X\n## Operacion\nRequest\n{json.dumps(payload)}'
        return post(client, 'documents', {'filename': 'x.md', 'content': base64.b64encode(text.encode()).decode()})['operations'][0]['preset']
    assert suggested({'txnRef': '1', 'acctNo': '2', 'paidAmount': 5, 'ccy': 'KES'}) == 'ProcessTxn'
    assert suggested({'foo': '1', 'bar': '2'}) is None
