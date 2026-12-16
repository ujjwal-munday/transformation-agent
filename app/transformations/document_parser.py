"""Find partner operations, sample payloads and field rules in a document.

Deterministic reading, not AI interpretation: everything returned was written in
the document, and every repair or guess is reported so a person can check it.
"""
import copy
import json
import re
from urllib.parse import parse_qsl, urlsplit
from lxml import etree
from app.core.observability import traced
from app.transformations.document_reader import read, read_text
from app.transformations.json_validation import strict_json
from app.transformations.structure import local_name
from app.transformations.workbench import leaves, normalize, path_name, xml_root

GENERIC = set('''sample samples example examples request requests response responses body header headers parameter parameters
params param field fields payload payloads json xml message messages format success successful failure failed error errors detail
details description specification specifications structure url uri endpoint method http https input output attributes attribute
data the a an of for and or to in api rest soap reply content type schema table positive negative callback query path possible
values codes code response-code status table-1 definition definitions raw'''.split())
REQUEST = re.compile(r'(?i)\b(requests?|req|inputs?|we send|you send|sent to)\b')
RESPONSE = re.compile(r'(?i)\b(responses?|resp|outputs?|repl(?:y|ies)|returns?|callback)\b')
FAILED = re.compile(r'(?i)\b(fail\w*|errors?|negative|invalid|unsuccessful|declined|rejected)\b')
HEADERS = re.compile(r'(?i)\bheaders?\b')
ENDPOINT = re.compile(r'(?i)\b(GET|POST|PUT|PATCH|DELETE)\b[\s:|]+((?:https?://|/)[^\s"\'<>|]+)')
URL = re.compile(r'(?i)https?://[^\s"\'<>|]+')
STATUS_NAMES = ('responsecode', 'statuscode', 'resultcode', 'respcode', 'returncode', 'code', 'status', 'result', 'txnstatus',
                'transactionstatus', 'success', 'errorcode')
COLUMNS = {
    'name': r'field( ?name)?|param(eter)?s?( ?name)?|attributes?( ?name)?|elements?( ?name)?|tags?( ?name)?|key|name|property|header( ?name)?',
    'type': r'(data ?)?type|format|data ?format',
    'required': r'mandatory.*|required\??|m ?/ ?o( ?/ ?c)?|presence|optional.*|is ?(mandatory|required)|cardinality|usage|m/o/c',
    'length': r'(max(imum)?\.? ?)?(length|size|len)( ?\(.*\))?',
    'description': r'descriptions?|remarks?|comments?|notes?|details?|meaning|explanation|definition',
    'example': r'(sample|example)s?( ?values?| ?data)?|values?|default',
}


def canonical(text):
    return re.sub(r'[^a-z0-9]', '', local_name(text).lower())


# ---------------------------------------------------------------- payloads

def balanced(text, start):
    """End of the JSON object opened at start, or None."""
    depth, quote = 0, False
    i = start
    while i < len(text):
        char = text[i]
        if quote:
            if char == '\\':
                i += 1
            elif char == '"':
                quote = False
        elif char == '"':
            quote = True
        elif char in '{[':
            depth += 1
        elif char in '}]':
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    return None


def parse_json(text):
    """Return (value, repairs). Repairs are limited to damage that documents commonly cause."""
    try:
        return strict_json(text), []
    except ValueError:
        pass
    repairs = []
    def change(label, value):
        nonlocal text
        if value != text:
            text = value
            repairs.append(label)
    # A sample that wraps over two lines leaves a line break inside a string.
    change('joined text that wrapped onto a new line', re.sub(r'"(?:\\.|[^"\\])*"', lambda m: re.sub(r'\s*\n\s*', '', m[0]), text))
    outside = r'("(?:\\.|[^"\\])*")'
    def code(pattern, replacement, value):
        return ''.join(piece if i % 2 else re.sub(pattern, replacement, piece) for i, piece in enumerate(re.split(outside, value)))
    change('removed comments', code(r'//[^\n]*|/\*[\s\S]*?\*/', '', text))
    change('removed “…” placeholders', code(r',?\s*(?:\.{3}|…)\s*', '', text))
    change('quoted values that were not valid JSON', code(r'(:\s*)(?!true\b|false\b|null\b|-?\d+(?:\.\d+)?\s*(?:[,}\]]|$))([A-Za-z<][^,{}\[\]\n"]*?)(\s*(?=[,}\n]|$))', r'\1"\2"\3', text))
    change('kept leading zeros by quoting the number', code(r'(:\s*)(0\d+)(?=\s*[,}\]\n])', r'\1"\2"', text))
    change('added a missing comma', re.sub(r'((?:"|\d|true|false|null|\}|\])\s*)\n(\s*"(?:\\.|[^"\\])*"\s*:)', lambda m: m[1].rstrip() + ',\n' + m[2], text))
    change('removed an extra comma', code(r',(\s*)$', r',\1', re.sub(r',(\s*[}\]])', r'\1', text)))
    return strict_json(text), repairs


def find_payloads(text):
    """Yield (position, format, payload, repairs, problem) for each sample in running text."""
    text = text.translate({0x201c: '"', 0x201d: '"', 0x201f: '"', 0x2018: "'", 0x2019: "'", 0xa0: ' ', 0x200b: None, 0xfeff: None})
    i = 0
    while i < len(text):
        start = re.compile(r'\{|<(?:\?xml|[A-Za-z_])').search(text, i)
        if not start:
            return
        i = start.start()
        if text[i] == '{':
            end = balanced(text, i)
            chunk = text[i:end] if end else ''
            if not end or not re.search(r'"[^"]*"\s*:', chunk):
                i += 1
                if not end and re.match(r'\{\s*"[^"]+"\s*:', text[i - 1:]):
                    yield i - 1, 'JSON', None, [], 'A JSON sample is cut off or its braces do not match.'
                    return
                continue
            try:
                value, repairs = parse_json(chunk)
                yield i, 'JSON', value, repairs, ''
            except (ValueError, RecursionError):
                yield i, 'JSON', None, [], 'A JSON sample could not be read. Check it for missing quotes or commas.'
            i = end
            continue
        root = re.compile(r'<([A-Za-z_][\w.:-]*)(?:\s[^<>]*)?>').search(text, i)
        if not root or re.search(r'\S', re.sub(r'<\?xml[^>]*\?>|<!--[\s\S]*?-->', '', text[i:root.start()])):
            i += 1
            continue
        closing = f'</{root[1]}>'
        end = text.find(closing, root.end())
        if end < 0:
            i = root.end()
            continue
        chunk = text[root.start():end + len(closing)]
        i = end + len(closing)
        if root[1].lower() in ('html', 'body', 'br', 'p', 'b', 'div', 'span') or '<' not in chunk[len(root[0]):-len(closing)]:
            continue
        try:
            xml_root(chunk)
            yield root.start(), 'XML', chunk, [], ''
        except (etree.XMLSyntaxError, ValueError):
            joined = re.sub(r'\s*\n\s*(?=[^<\s])', '', chunk)
            try:
                xml_root(joined)
                yield root.start(), 'XML', joined, ['joined text that wrapped onto a new line'], ''
            except (etree.XMLSyntaxError, ValueError):
                yield root.start(), 'XML', None, [], 'An XML sample could not be read. Check it for mismatched tags or undeclared prefixes.'


# ---------------------------------------------------------------- field tables

def columns(row):
    found = {}
    for index, cell in enumerate(row):
        text = re.sub(r'\s+', ' ', cell).strip().lower()
        for kind, pattern in COLUMNS.items():
            if kind not in found and text and re.fullmatch(pattern, text):
                found[kind] = index
                break
    return found


def is_required(text, heading):
    value = text.strip().lower()
    if not value:
        return None
    if re.match(r'(conditional|c\b)', value):
        return None
    yes = bool(re.match(r'(m\b|mandatory|y\b|yes|true|required|1|always)', value)) and not re.match(r'(1?\s*\.\.|0)', value)
    no = bool(re.match(r'(o\b|optional|n\b|no\b|false|not |0)', value))
    if heading.strip().lower().startswith('optional') and value[0] in 'yntf':
        yes, no = no, yes
    return True if yes else False if no else None


def read_fields(rows):
    header = columns(rows[0]) if rows else {}
    if 'name' not in header or len(header) < 2:
        return []
    fields = []
    cell = lambda row, kind: row[header[kind]].strip() if kind in header and header[kind] < len(row) else ''
    for row in rows[1:]:
        name = re.sub(r'\s+', '', cell(row, 'name')).strip('"\'`*').replace('[]', '.0').replace('/', '.').strip('.')
        if not re.fullmatch(r'[A-Za-z_@][\w.:@-]{0,120}', name) and not re.fullmatch(r'\d{1,3}', name):
            continue
        item = {'name': name}
        kind = cell(row, 'type').lower()
        if re.search(r'bool', kind):
            item['type'] = 'boolean'
        elif re.search(r'\b(int|integer|number|numeric|decimal|double|float|long|amount|n)\b', kind):
            item['type'] = 'number'
        elif re.search(r'array|list', kind):
            item['type'] = 'array'
        elif re.search(r'object|complex', kind):
            item['type'] = 'object'
        elif kind:
            item['type'] = 'string'
        required = is_required(cell(row, 'required'), rows[0][header['required']]) if 'required' in header else None
        if required is not None:
            item['required'] = required
        length = cell(row, 'length') or ' '.join(re.findall(r'\((?:max\s*)?(\d+)\)', cell(row, 'type')))
        bounds = [int(n) for n in re.findall(r'\d+', length)]
        if bounds and max(bounds) <= 5000 and item.get('type') not in ('array', 'object'):
            if len(bounds) > 1 and re.search(r'\d\s*(-|–|to|\.\.)\s*\d', length):
                item['min_length'], item['max_length'] = min(bounds), max(bounds)
            elif re.search(r'(?i)fixed|exact', length):
                item['length'] = bounds[0]
            else:
                item['max_length'] = bounds[0]
        description = re.sub(r'\s+', ' ', cell(row, 'description'))
        if description:
            item['description'] = description[:300]
            choice = re.search(r'(?i)(?:possible|allowed|accepted|valid)\s+values?(?:\s+(?:are|is))?\s*[:=-]?\s*(.+)|one of\s*[:(]?\s*(.+)', description)
            if choice:
                text = re.split(r'\.\s|[;)]', choice[1] or choice[2])[0]
                values = [v.strip(' "\'`.') for v in re.split(r',|/|\||\bor\b|\band\b', text)]
                if 1 < len(values) <= 30 and all(re.fullmatch(r'[\w.-]{1,40}', v) for v in values):
                    item['enum'] = values
        example = cell(row, 'example')
        if example and len(example) <= 200 and '\n' not in example:
            item['example'] = example.strip('"')
        fields.append(item)
    return fields


def sample_from_fields(fields):
    """Build a target example when the document only has a field table."""
    result = {}
    for item in fields:
        parts = item['name'].split('.')
        if item.get('type') in ('array', 'object') or parts[0].startswith('@'):
            continue
        node = result
        for part in parts[:-1]:
            if part == '0':
                continue
            following = parts[parts.index(part) + 1]
            node = node.setdefault(part, [{}] if following == '0' else {})
            if isinstance(node, list):
                node = node[0]
            if not isinstance(node, dict):
                break
        if not isinstance(node, dict):
            continue
        example = item.get('example', '')
        if item.get('type') == 'number':
            example = float(example) if re.fullmatch(r'-?\d+\.\d+', example) else int(example) if re.fullmatch(r'-?[1-9]\d{0,14}|0', example) else 0
        elif item.get('type') == 'boolean':
            example = example.lower() == 'true'
        node[parts[-1]] = example
    return result


def attach(fields, payload, fmt):
    """Give each documented field its path in the sample; drop nothing silently."""
    try:
        paths = [path_name(path) for path, _ in leaves(normalize(payload, fmt)) if not any(isinstance(p, int) and p > 0 for p in path)]
    except (ValueError, TypeError, etree.XMLSyntaxError):
        return fields, []
    clean = {path: [canonical(p) for p in re.sub(r'\{[^}]*\}', '', path).split('.') if not p.isdigit()] or [path] for path in paths}
    missing = []
    for item in fields:
        wanted = [canonical(p) for p in item['name'].split('.') if not p.isdigit()] or [item['name']]
        matches = [path for path, parts in clean.items() if parts[-len(wanted):] == wanted]
        if len(matches) == 1:
            item['path'] = matches[0]
        elif not matches and item.get('type') not in ('array', 'object') and item.get('required'):
            missing.append(item['name'])
    return fields, missing


# ---------------------------------------------------------------- operations

def new_operation(name, page=None):
    return {'name': name, 'page': page, 'method': '', 'url': '', 'request': None, 'response': None, 'errorResponse': None,
            'headers': [], 'tables': {'request': [], 'response': []}, 'warnings': []}


def title(text):
    text = re.sub(r'^\s*(?:(?:section|chapter)\s+)?[\dIVX]+(?:\.\d+)*[.):]?\s+', '', text.strip())
    return re.sub(r'\s+', ' ', text).strip(' :.-–')[:90]


def is_generic(text):
    words = re.findall(r'[a-z][a-z-]*', text.lower())
    return not words or all(word in GENERIC for word in words)


def looks_like_response(payload, fmt):
    try:
        names = {canonical(path[-1]) for path, _ in leaves(normalize(payload, fmt)) if isinstance(path[-1], str)}
    except (ValueError, TypeError, etree.XMLSyntaxError):
        return False
    return bool(names & {'responsecode', 'statuscode', 'resultcode', 'respcode', 'responsemessage', 'statusmessage', 'responsedescription',
                         'resultdescription', 'errorcode', 'errormessage', 'success', 'statusdescription'})


def looks_failed(payload, fmt):
    try:
        values = [str(v).lower() for p, v in leaves(normalize(payload, fmt)) if canonical(p[-1]) in STATUS_NAMES or 'message' in canonical(p[-1])]
    except (ValueError, TypeError, etree.XMLSyntaxError):
        return False
    return any(re.search(r'\b(fail\w*|error|invalid|declined|rejected|false)\b', v) for v in values)


def parse_blocks(blocks):
    operations, problems = [], []
    current, role, failed, in_headers, document = None, None, False, False, ''
    run = []                 # consecutive text lines, searched together for payloads

    def operation(page=None):
        nonlocal current
        if current is None:
            current = new_operation('Operation ' + str(len(operations) + 1), page)
            operations.append(current)
        return current

    def labels(text):
        nonlocal role, failed, in_headers
        asked, answered = REQUEST.search(text), RESPONSE.search(text)
        if asked or answered:
            # “Response to a payment request” is about the response.
            role = 'request' if asked and (not answered or asked.start() < answered.start()) else 'response'
            failed = bool(FAILED.search(text)) and role == 'response'
            in_headers = bool(HEADERS.search(text))
        elif FAILED.search(text):
            failed = role == 'response'
        elif HEADERS.search(text):
            in_headers = True

    def endpoint(text, page):
        match = ENDPOINT.search(text)
        link = match[2] if match else (URL.search(text) or [''])[0] if re.search(r'(?i)\b(url|uri|endpoint|curl)\b', text) else ''
        method = match[1].upper() if match else (re.search(r'(?i)\bmethod\b\W{0,4}(GET|POST|PUT|PATCH|DELETE)\b', text) or ['', ''])[1].upper()
        if not link and not method:
            return
        item = operation(page)
        if link and not item['url']:
            item['url'] = link.rstrip('.,;)')
        if method and not item['method']:
            item['method'] = method
        elif re.search(r'\bcurl\b', text) and not item['method'] and not re.search(r'\s(-G|--get)\b', text):
            item['method'] = 'POST'  # curl sends a POST when the command carries a body.

    def add(fmt, payload, repairs, page):
        nonlocal role
        item = operation(page)
        kind = role
        if kind is None or (item[kind] is not None and not failed):
            kind = 'response' if looks_like_response(payload, fmt) or item['request'] else 'request'
        record = {'format': fmt, 'payload': payload, 'page': page}
        if kind == 'response' and (failed or (item['response'] and looks_failed(payload, fmt))):
            item['errorResponse'] = item['errorResponse'] or record
        elif item[kind] is None:
            item[kind] = record
        if repairs:
            item['warnings'].append(f'Page {page}: ' * bool(page) + f'Repaired the {kind} sample: {", ".join(repairs)}.')

    def flush():
        nonlocal role
        if not run:
            return
        text = '\n'.join(line for line, _ in run)
        starts, total = [], 0
        for line, page in run:
            starts.append((total, page))
            total += len(line) + 1
        before = 0
        for position, fmt, payload, repairs, problem in find_payloads(text):
            for line in text[before:position].splitlines():
                if len(line) < 160:
                    labels(line)
                    endpoint(line, None)
            page = next((p for s, p in reversed(starts) if s <= position), None)
            if problem:
                problems.append((f'Page {page}: ' if page else '') + problem)
            else:
                add(fmt, payload, repairs, page)
            before = position + 1
            end = balanced(text, position) if fmt == 'JSON' else None
            before = end or before
        for line in text[before:].splitlines():
            if len(line) < 160 and not re.match(r'\s*[<{}"\]]', line):
                labels(line)
                endpoint(line, run[-1][1])
        run.clear()

    for block in blocks:
        if block.kind == 'text':
            numbered = re.match(r'\s*\d+(\.\d+)*[.)]?\s+[A-Z][\w /&()-]{2,70}$', block.text)
            if not (numbered and not any(c in block.text for c in '{}<>"=')):
                run.append((block.text, block.page))
                continue
        if block.kind == 'table':
            texts = [cell for row in block.rows for cell in row if cell]
            # Samples are often pasted into a one-cell box.
            if any(re.search(r'\{\s*["“”]|<[A-Za-z_][\w:.-]*[\s>]', cell) for cell in texts):
                for row in block.rows:
                    run.append(('\n'.join(cell for cell in row if cell), block.page))
                continue
            flush()
            fields = read_fields(block.rows)
            if fields:
                item = operation(block.page)
                if in_headers:
                    item['headers'] += fields
                    in_headers = False
                else:
                    item['tables'][role or 'request'] += fields
            else:
                for row in block.rows:
                    labels(' '.join(row)) if len(row) < 3 and not any(len(c) > 60 for c in row) else None
                    endpoint(' '.join(row), block.page)
            continue
        flush()
        name = title(block.text)
        if is_generic(name):
            labels(name)
            continue
        document = document or name
        bare = re.sub(r'(?i)\b(sample|example|request|response|success(ful)?|failure|failed|error|json|xml|payload|body)\b', '', name).strip(' -–:')
        # “Payment request” and “Payment response” are two halves of one operation.
        if current and bare and canonical(bare) == canonical(current['base']):
            labels(name)
            continue
        current = new_operation(name, block.page)
        current['base'] = bare or name
        operations.append(current)
        role, failed, in_headers = None, False, False
        labels(name) if bare != name else None
        endpoint(block.text, block.page)
    flush()
    return operations, problems, document


def finish(operations):
    ready = []
    for item in operations:
        item.pop('base', None)
        tables = item.pop('tables')
        for side in ('request', 'response'):
            fields = tables[side]
            if item[side] is None and fields:
                payload = sample_from_fields(fields)
                if payload:
                    item[side] = {'format': 'JSON', 'payload': payload, 'page': item['page']}
                    item['warnings'].append(f'No {side} sample was found, so one was built from its field table. Check the structure.')
            if item[side] is None:
                continue
            fields, missing = attach(fields, item[side]['payload'], item[side]['format'])
            item[side]['fields'] = fields
            if missing:
                item['warnings'].append(f'Mandatory in the {side} table but not in its sample: {", ".join(missing[:8])}.')
        if item['request'] is None and item['method'] == 'GET' and '?' in item['url']:
            query = dict(parse_qsl(urlsplit(item['url']).query, keep_blank_values=True))
            if query:
                item['request'] = {'format': 'JSON', 'payload': query, 'page': item['page'], 'fields': []}
                item['warnings'].append('This request sends query parameters. They are shown as a JSON object; your connector must place them in the URL.')
        if item['request'] or item['response']:
            ready.append(item)
    return ready


def from_postman(data):
    operations = []
    variables = {v.get('key'): str(v.get('value', '')) for v in data.get('variable') or [] if isinstance(v, dict)}
    fill = lambda text: re.sub(r'\{\{([^}]+)\}\}', lambda m: variables.get(m[1]) or m[1], text or '')
    def body(text, item, side):
        found = next((f for f in find_payloads(fill(text)) if f[2] is not None), None)
        return {'format': found[1], 'payload': found[2], 'page': None} if found else None
    def walk(items):
        for entry in items or []:
            if not isinstance(entry, dict):
                continue
            if 'item' in entry:
                walk(entry['item'])
            request = entry.get('request')
            if not isinstance(request, dict):
                continue
            item = new_operation(str(entry.get('name') or 'Request')[:90])
            url = request.get('url')
            item['url'] = fill(url.get('raw') if isinstance(url, dict) else url)
            item['method'] = str(request.get('method') or '').upper()
            item['headers'] = [{'name': h['key'], 'example': 'Bearer …' if 'auth' in h['key'].lower() else fill(str(h.get('value', '')))}
                               for h in request.get('header') or [] if isinstance(h, dict) and h.get('key')]
            content = request.get('body') or {}
            if content.get('mode') in ('urlencoded', 'formdata'):
                form = {p['key']: fill(str(p.get('value', ''))) for p in content.get(content['mode']) or [] if p.get('key')}
                item['request'] = {'format': 'JSON', 'payload': form, 'page': None} if form else None
            else:
                item['request'] = body(content.get('raw'), item, 'request')
            for response in entry.get('response') or []:
                record = body(response.get('body'), item, 'response')
                if not record:
                    continue
                bad = (response.get('code') or 200) >= 400 or looks_failed(record['payload'], record['format'])
                side = 'errorResponse' if bad else 'response'
                item[side] = item[side] or record
            if item['request'] and not item['response']:
                item['warnings'].append('This request has no saved response. Save an example response in Postman, or paste one.')
            operations.append(item)
    walk(data.get('item'))
    return operations


def from_openapi(data):
    def resolve(node, seen=()):
        while isinstance(node, dict) and '$ref' in node:
            reference = node['$ref']
            if reference in seen or not isinstance(reference, str) or not reference.startswith('#/'):
                return {}
            seen += (reference,)
            node = data
            for key in reference[2:].split('/'):
                node = node.get(key.replace('~1', '/').replace('~0', '~'), {}) if isinstance(node, dict) else {}
        return node if isinstance(node, dict) else {}
    def build(schema, fields, path='', depth=0, required=False):
        schema = resolve(schema)
        if depth > 12:
            return ''
        if schema.get('allOf'):
            merged = {'properties': {}, 'required': []}
            for option in map(resolve, schema['allOf']):
                merged['properties'].update(option.get('properties') or {})
                merged['required'] += option.get('required') or []
            schema = {**schema, **merged}
        for option in ('oneOf', 'anyOf'):
            if schema.get(option):
                schema = resolve(schema[option][0])
        kind = schema.get('type')
        kind = next((k for k in kind if k != 'null'), 'string') if isinstance(kind, list) else kind
        if kind == 'object' or schema.get('properties'):
            needed = schema.get('required') or []
            return {name: build(child, fields, f'{path}.{name}'.strip('.'), depth + 1, name in needed)
                    for name, child in (schema.get('properties') or {}).items()}
        if kind == 'array':
            return [build(schema.get('items') or {}, fields, path + '.0', depth + 1)]
        item = {'name': path, 'type': {'integer': 'number', 'number': 'number', 'boolean': 'boolean'}.get(kind, 'string'), 'required': required}
        for source, target in (('maxLength', 'max_length'), ('minLength', 'min_length'), ('minimum', 'min'), ('maximum', 'max')):
            if isinstance(schema.get(source), (int, float)):
                item[target] = schema[source]
        if schema.get('enum'):
            item['enum'] = [str(v) for v in schema['enum'] if v is not None][:30]
        if schema.get('description'):
            item['description'] = str(schema['description'])[:300]
        fields.append(item)
        example = schema.get('example', schema.get('default', (schema.get('enum') or [None])[0]))
        if example is None or isinstance(example, (dict, list)):
            return 0 if item['type'] == 'number' else False if item['type'] == 'boolean' else ''
        return example
    def side(content):
        media = content.get('content') or {}
        chosen = next((media[m] for m in media if 'json' in m), None) or next(iter(media.values()), None)
        schema = (chosen or {}).get('schema') or content.get('schema')
        fields = []
        payload = build(schema, fields) if schema else None
        example = (chosen or {}).get('example') or next((resolve(e).get('value') for e in ((chosen or {}).get('examples') or {}).values()), None)
        payload = example if isinstance(example, dict) else payload
        return ({'format': 'JSON', 'payload': payload, 'page': None}, fields) if isinstance(payload, dict) and payload else (None, [])
    operations = []
    for path, methods in (data.get('paths') or {}).items():
        for method, spec in (methods or {}).items() if isinstance(methods, dict) else ():
            if method not in ('get', 'post', 'put', 'patch', 'delete') or not isinstance(spec, dict):
                continue
            item = new_operation(str(spec.get('summary') or spec.get('operationId') or f'{method.upper()} {path}')[:90])
            server = next((s.get('url', '') for s in data.get('servers') or [] if isinstance(s, dict)), '')
            item['method'], item['url'] = method.upper(), server.rstrip('/') + path
            parameters = [resolve(p) for p in spec.get('parameters') or []]
            content = resolve(spec.get('requestBody')) or next((p for p in parameters if p.get('in') == 'body'), {})
            item['request'], item['tables']['request'] = side(content)
            item['headers'] = [{'name': p['name'], 'required': bool(p.get('required'))} for p in parameters if p.get('in') == 'header' and p.get('name')]
            query = [p for p in parameters if p.get('in') in ('query', 'path', 'formData') and p.get('name')]
            if item['request'] is None and query:
                schema = {'type': 'object', 'properties': {p['name']: p.get('schema') or p for p in query}, 'required': [p['name'] for p in query if p.get('required') is True]}
                item['request'] = {'format': 'JSON', 'payload': build(schema, item['tables']['request']), 'page': None}
                item['warnings'].append('This request sends URL parameters. They are shown as a JSON object; your connector must place them in the URL.')
            for code, answer in (spec.get('responses') or {}).items():
                record, fields = side(resolve(answer))
                if record and str(code).startswith('2') and not item['response']:
                    item['response'], item['tables']['response'] = record, fields
                elif record and not item['errorResponse'] and not str(code).startswith('2'):
                    item['errorResponse'] = record
            operations.append(item)
    return operations


@traced('app.transformations.document_parser.parse_document', level=20)
def parse_document(filename, data):
    kind, blocks = read(filename, data)
    problems, name = [], ''
    if kind in ('json', 'yaml', 'yml', 'postman_collection'):
        text = data.decode('utf-8-sig', errors='replace')
        try:
            if kind in ('yaml', 'yml'):
                import yaml
                spec = yaml.safe_load(text)
            else:
                spec = json.loads(text)
        except Exception as exc:
            raise ValueError('This file is not valid ' + ('YAML.' if kind in ('yaml', 'yml') else 'JSON.')) from exc
        if isinstance(spec, dict) and isinstance(spec.get('item'), list):
            operations, name = from_postman(spec), str((spec.get('info') or {}).get('name') or '')
        elif isinstance(spec, dict) and isinstance(spec.get('paths'), dict):
            operations, name = from_openapi(spec), str((spec.get('info') or {}).get('title') or '')
        elif isinstance(spec, dict):
            item = new_operation('Operation 1')
            item['response' if looks_like_response(spec, 'JSON') else 'request'] = {'format': 'JSON', 'payload': spec, 'page': None}
            operations = [item]
        else:
            raise ValueError('Upload a Postman collection, an OpenAPI file, or a JSON sample that starts with {.')
    else:
        operations, problems, name = parse_blocks(blocks)
        if kind == 'xlsx':
            name = ''  # The first sheet names an operation, not the partner.
        elif any(item['name'] == name and (item['request'] or item['response']) for item in operations):
            name = ''  # No document title: the first heading is already an API.
    operations = finish(operations)
    if len(operations) > 60:
        operations = operations[:60]
        problems.append('Only the first 60 operations are shown.')
    if not operations:
        raise ValueError((' '.join(problems[:3]) + ' ' if problems else '') + 'No request or response samples or field tables were found in this document. '
                         'It needs at least one JSON or XML sample, or a table of field names.')
    for index, item in enumerate(operations, 1):
        item['id'] = f'op{index}'
        if not item['response']:
            item['warnings'].append('No response was found for this operation.')
        if not item['request']:
            item['warnings'].append('No request was found for this operation.')
        item['warnings'] = list(dict.fromkeys(item['warnings']))
    partner = re.sub(r'(?i)\b(api|rest|soap|integration|specifications?|specs?|documents?|documentation|docs?|guide|manual|technical|interface|collection|postman|v?\d+(\.\d+)*|final|draft|partners?)\b', ' ',
                     re.sub(r'[_\-.]+', ' ', name if name and not is_generic(name) else filename.rsplit('.', 1)[0]))
    return {'partner': re.sub(r'\s+', ' ', partner).strip(' -–:')[:60] or filename.rsplit('.', 1)[0][:60],
            'filename': filename, 'kind': kind, 'operations': copy.deepcopy(operations), 'warnings': list(dict.fromkeys(problems))}
