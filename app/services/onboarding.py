"""From a partner's samples and field rules to tested transformations, in one call."""
import json
import re
from fastapi import HTTPException
from lxml import etree
from app.core.observability import exception_event, traced
from app.schemas.onboarding import OnboardRequest
from app.schemas.transformations import TransformationChatRequest, TransformationTestRequest
from app.services import presets, transformations
from app.services.field_learning import current_model
from app.transformations.document_parser import STATUS_NAMES, canonical, parse_document
from app.transformations.payload_generator import generate_payload
from app.transformations.workbench import leaves, normalize, path_name, xml_root

MAX_TESTS = 8


@traced('app.services.onboarding.read_document', level=20)
def read_document(request, user, db):
    import base64
    import binascii
    try:
        data = base64.b64decode(request.content, validate=True)
        result = parse_document(re.split(r'[\\/]', request.filename)[-1], data)
    except binascii.Error as exc:
        raise HTTPException(422, 'The file did not arrive intact. Upload it again.') from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        exception_event('app.services.onboarding.read_document', exc, handled=True)
        raise HTTPException(422, 'This document could not be read. Save it again, or upload it in another format.') from exc
    available = presets.all_presets(user, db)
    for item in result['operations']:
        item['preset'] = presets.suggest(item['name'], available)
        if item['preset'] is None and item['request']:
            item['preset'] = presets.suggest_by_fields(item['request']['payload'], item['request']['format'], available, current_model(user.id, db))
    return {'success': True, 'data': result}


def fields_of(payload, fmt):
    return {path_name(path): value for path, value in leaves(normalize(payload, fmt))}


def put(payload, path, value):
    """Place a partner's sample value in our sample, keeping our field's own type."""
    node, parts = payload, path.split('.')
    try:
        for part in parts[:-1]:
            node = node[int(part)] if isinstance(node, list) else node[part]
        key = int(parts[-1]) if isinstance(node, list) else parts[-1]
        old = node[key]
    except (KeyError, IndexError, ValueError, TypeError):
        return
    if isinstance(old, bool):
        value = str(value).lower() == 'true'
    elif isinstance(old, (int, float)):
        if not re.fullmatch(r'-?\d{1,15}(\.\d+)?', str(value)):
            return
        value = float(value) if '.' in str(value) else int(value)
    elif value is not None:
        value = str(value).lower() if isinstance(value, bool) else str(value)
    if value not in ('', None):
        node[key] = value


def rules_for(rows, fields, sample):
    """Turn the partner's field table into checks on our mapped fields."""
    described = {f.path: f for f in fields if f.path}
    rules, skipped = {}, []
    def add(source, kind, value, message, tighter=None):
        existing = rules.get((source, kind))
        if existing and tighter and value is not None:
            value = tighter(value, existing['value'])
        rules[(source, kind)] = {'field': source, 'type': kind, **({'value': value} if value is not None else {}),
                                 'message': message, 'on_failure': 'stop'}
    for row in rows:
        field, source = described.get(row['target_field']), row['source_field']
        if not field or not source or source.startswith('='):
            continue
        if source.startswith('@'):
            if field.required or field.max_length:
                skipped.append(field.name)
            continue
        name = field.name or row['target_field']
        optional = not field.required
        if field.required:
            add(source, 'required', None, f'{name} is required by the partner')
        # A check also rejects a missing value, so limits on optional fields would make them mandatory.
        if optional and any(v is not None for v in (field.length, field.min_length, field.max_length, field.enum, field.min, field.max)):
            skipped.append(name)
            continue
        if optional:
            continue
        if field.length:
            add(source, 'length', field.length, f'{name} must be {field.length} characters')
        if field.min_length and field.min_length > 1:
            add(source, 'min_length', field.min_length, f'{name} must be at least {field.min_length} characters', max)
        if field.max_length:
            add(source, 'max_length', field.max_length, f'{name} must be at most {field.max_length} characters', min)
        if field.enum:
            add(source, 'enum', ','.join(field.enum), f'{name} must be one of {", ".join(field.enum)}')
        if field.min is not None:
            add(source, 'min', field.min, f'{name} must be at least {field.min:g}', max)
        if field.max is not None:
            add(source, 'max', field.max, f'{name} must be at most {field.max:g}', min)
        if field.type == 'number' and not isinstance(sample.get(source), (int, float)):
            add(source, 'type', 'number', f'{name} must be a number')
    return list(rules.values()), skipped


def blank_when_missing(rows, skip=()):
    """A missing optional field must give a blank value, not a failed transformation."""
    return [{'field': row['source_field'], 'type': 'required', 'on_failure': 'fallback', 'fallback_value': ''}
            for row in rows if row['source_field'] and row['source_field'][0] not in '@=' and row['source_field'] not in skip]


def label(path):
    return re.sub(r'\{[^}]*\}', '', path).split('.')[-1]


def status_condition(success, failure, preset, controlled):
    """Map the partner's result code to our own status values."""
    status = preset.get('status')
    if not status or not status.get('field') or status['field'] in controlled:
        return None, ''
    good = fields_of(success.payload, success.format)
    bad = fields_of(failure.payload, failure.format) if failure else {}
    options = [(STATUS_NAMES.index(canonical(path.split('.')[-1])), path) for path in good
               if canonical(path.split('.')[-1]) in STATUS_NAMES and good[path] not in (None, '')]
    # A value that differs between the success and failure samples is the real indicator.
    differs = [o for o in options if o[1] in bad and bad[o[1]] != good[o[1]]]
    options = sorted(differs or options)
    if not options:
        return None, 'No result code was found in the partner response, so our status is not set automatically.'
    path = options[0][1]
    value = good[path]
    text = str(value).lower() if isinstance(value, bool) else str(value)
    condition = {'target': status['field'], 'branches': [{'field': path, 'operator': 'eq', 'value': text, 'then': status['success']}],
                 'else': status['failure']}
    note = '' if differs else f'“{label(path)} = {text}” is treated as success. The document has no failed example to confirm it.'
    return condition, note


def run_tests(data, context, source, failure, preset, user, db):
    """Our sample first, then inputs that try each rule. Stops when the renderer is unreachable."""
    results = []
    def run(name, payload, rejection=False):
        outcome = transformations.test_template(TransformationTestRequest(
            template=data['template'], input_payload=payload, source_format=context.source.format,
            target_format=context.target.format, direction=context.direction), user, db)['data']
        stopped = outcome['stage'] == 'runtime' and any(
            outcome['error'].startswith(r.get('message') or '\0') for r in data['validations'])
        results.append({'name': name, 'input': payload, 'result': outcome, 'expected': 'reject' if rejection else 'render',
                        'ok': stopped if rejection else outcome['passed']})
    try:
        run('Your example', source)
        if results[0]['ok'] and failure:
            run('Partner failure', failure.payload)
            status = preset.get('status') or {}
            if results[-1]['ok'] and status.get('field') and any(c['target'] == status['field'] for c in data['conditions']):
                results[-1]['ok'] = fields_of(results[-1]['result']['output'], context.target.format).get(status['field']) in (status['failure'], str(status['failure']))
        if results[0]['ok'] and isinstance(source, dict):
            seen = set()
            for rule in data['validations']:
                if rule['type'] != 'required' or rule.get('on_failure') == 'fallback' or rule['field'] in seen or len(results) >= MAX_TESTS - 1:
                    continue
                seen.add(rule['field'])
                broken = json.loads(json.dumps(source))
                node, parts = broken, rule['field'].split('.')
                try:
                    for part in parts[:-1]:
                        node = node[int(part)] if isinstance(node, list) else node[part]
                    node[int(parts[-1]) if isinstance(node, list) else parts[-1]] = ''
                except (KeyError, IndexError, ValueError, TypeError):
                    continue
                run(f'{rule["field"]} is empty', broken, rejection=True)
        if results[0]['ok'] and data.get('collections'):
            xml = context.source.format == 'XML'
            extra = [] if xml else generate_payload(data['template'], 'JSON', context.direction)['input_scenarios']
            for item in extra:
                if 'empty' in item['name'] or 'multiple items' in item['name']:
                    path = item['name'].split(':')[0].replace('body.request.', '').replace('body.', '')
                    changed = json.loads(json.dumps(source))
                    node, parts = changed, path.split('.')
                    for part in parts[:-1]:
                        node = node[part]
                    if not isinstance(node.get(parts[-1]), list):
                        continue
                    node[parts[-1]] = [] if 'empty' in item['name'] else node[parts[-1]] * 2
                    if len(results) < MAX_TESTS:
                        run(f'{path}: {"empty list" if "empty" in item["name"] else "several items"}', changed)
    except HTTPException as exc:
        return results, str(exc.detail)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        exception_event('app.services.onboarding.run_tests', exc, handled=True)
    return results, ''


def build(direction, ours, partner, preset, failure, request, user, db):
    sent = direction == 'REQUEST'
    fmt = 'XML' if isinstance(ours, str) else 'JSON'
    source, target = ((fmt, ours), (partner.format, partner.payload)) if sent else ((partner.format, partner.payload), (fmt, ours))
    context = TransformationChatRequest(direction=direction, use_learned=request.use_learned,
        source={'format': source[0], 'payload': source[1]}, target={'format': target[0], 'payload': target[1]})
    first, notes = transformations.preview(context, user, db), []
    changes = {}
    payload = context.source.payload
    if sent:
        if fmt == 'JSON':
            # Realistic input: the partner's own sample values, in our fields.
            wanted = fields_of(partner.payload, partner.format)
            payload = json.loads(json.dumps(payload))
            for row in first['mappings']:
                if row['source_field'] and not row['source_field'].startswith(('@', '=', 'header')):
                    put(payload, row['source_field'], wanted.get(row['target_field']))
        rules, skipped = rules_for(first['mappings'], partner.fields, fields_of(payload, fmt))
        optional = {f.path for f in partner.fields if f.path and f.required is False}
        needed = {r['field'] for r in rules}
        changes['validations'] = rules + blank_when_missing([r for r in first['mappings'] if r['target_field'] in optional], needed)
        if skipped:
            notes.append('Limits on optional or calculated fields are not checked, because a check would make them mandatory: ' + ', '.join(dict.fromkeys(skipped)) + '.')
    else:
        condition, note = status_condition(partner, failure, preset, {c['target'] for c in first['conditions']})
        if condition:
            changes['conditions'] = [condition]
        if note:
            notes.append(note)
        # Declined payments usually leave out receipts, names and balances.
        inside_lists = {r['source_field'] for r in first['mappings'] if re.search(r'\.\d+(\.|$)', r['source_field'])}
        changes['validations'] = blank_when_missing(first['mappings'], inside_lists)
    context = context.model_copy(update={**changes, 'source': context.source.model_copy(update={'payload': payload})})
    data = transformations.transformation_chat(context, user, db)['data']
    data['warnings'] += notes
    tests, problem = run_tests(data, context, payload, failure, preset, user, db) if request.run_tests else ([], '')
    data.pop('request', None)
    data.pop('runtime_input', None)
    return {'direction': direction, 'source': payload, 'target': context.target.payload, 'source_format': context.source.format,
            'target_format': context.target.format, 'result': data, 'tests': tests, 'test_problem': problem}


@traced('app.services.onboarding.onboard', level=20)
def onboard(request: OnboardRequest, user, db):
    preset = presets.all_presets(user, db).get(request.preset)
    if preset is None:
        raise HTTPException(404, 'This standard API no longer exists. Choose another one.')
    if request.request is None and request.response is None:
        raise HTTPException(422, 'Send the partner request, the partner response, or both.')
    results, problems = {}, {}
    for side, direction in (('request', 'REQUEST'), ('response', 'RESPONSE')):
        partner = getattr(request, side)
        if partner is None:
            continue
        try:
            if partner.format == 'XML':
                xml_root(partner.payload)
            results[side] = build(direction, presets.copy_of(preset, side), partner, preset,
                                  request.errorResponse if side == 'response' else None, request, user, db)
        except HTTPException as exc:
            problems[side] = str(exc.detail)
        except (ValueError, TypeError, KeyError, etree.XMLSyntaxError) as exc:
            problems[side] = str(exc) or 'This payload could not be transformed.'
    return {'success': True, 'data': {'preset': {'id': preset['id'], 'name': preset['name'], 'custom': preset['custom']},
                                      **results, 'problems': problems}}
