"""Read partner documents into ordered text and tables. Nothing is stored or sent anywhere."""
import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from lxml import etree

MAX_BYTES = 10_000_000
MAX_UNPACKED = 60_000_000
MAX_PAGES = 150
WORD = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
SHEET = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
RELATION = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'


@dataclass
class Block:
    kind: str                     # heading, text or table
    text: str = ''
    rows: list = field(default_factory=list)
    page: int | None = None


def xml(data):
    return etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False))


def archive(data):
    try:
        package = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError('This file is damaged or password protected. Save it again without a password.') from exc
    if sum(item.file_size for item in package.infolist()) > MAX_UNPACKED:
        raise ValueError('This document is too large once unpacked. Split it and upload the API sections.')
    return package


def part(package, name):
    try:
        return xml(package.read(name))
    except KeyError as exc:
        raise ValueError('This Office file is missing its main content. Save it again and retry.') from exc


def read_docx(data):
    body = part(archive(data), 'word/document.xml').find(WORD + 'body')
    def words(node):
        out = []
        for item in node.iter(WORD + 't', WORD + 'br', WORD + 'cr', WORD + 'tab', WORD + 'p'):
            if item.tag == WORD + 't':
                out.append(item.text or '')
            elif item.tag == WORD + 'tab':
                out.append('\t')
            elif item.tag != WORD + 'p' or (item is not node and out):
                out.append('\n')
        return ''.join(out)
    blocks = []
    def walk(parent):
        for node in parent:
            if node.tag == WORD + 'p':
                style = node.find(f'{WORD}pPr/{WORD}pStyle')
                name = (style.get(WORD + 'val') or '') if style is not None else ''
                text = words(node)
                if text.strip():
                    blocks.append(Block('heading' if re.match(r'(?i)heading|title', name) else 'text', text))
            elif node.tag == WORD + 'tbl':
                blocks.append(Block('table', rows=[[words(cell).strip() for cell in row.findall(WORD + 'tc')]
                                                   for row in node.findall(WORD + 'tr')]))
            elif node.tag == WORD + 'sdt':
                content = node.find(WORD + 'sdtContent')
                if content is not None:
                    walk(content)
    walk(body)
    return blocks


def read_xlsx(data):
    package = archive(data)
    names = set(package.namelist())
    shared = []
    if 'xl/sharedStrings.xml' in names:
        shared = [''.join(t.text or '' for t in item.iter(SHEET + 't')) for item in part(package, 'xl/sharedStrings.xml')]
    targets = {r.get('Id'): r.get('Target') for r in part(package, 'xl/_rels/workbook.xml.rels')}
    blocks = []
    for sheet in part(package, 'xl/workbook.xml').iter(SHEET + 'sheet'):
        target = targets.get(sheet.get(RELATION + 'id'), '')
        path = target.lstrip('/') if target.startswith('/') else 'xl/' + target
        if path not in names:
            continue
        blocks.append(Block('heading', sheet.get('name') or 'Sheet'))
        table = []
        def flush():
            # One-column runs are notes or payloads, not tables.
            for row in table if table and max(len([c for c in r if c]) for r in table) < 2 else ():
                blocks.append(Block('text', next((c for c in row if c), '')))
            if table and max(len([c for c in r if c]) for r in table) >= 2:
                blocks.append(Block('table', rows=list(table)))
            table.clear()
        last = 0
        for row in part(package, path).iter(SHEET + 'row'):
            number = int(row.get('r') or last + 1)
            # Excel leaves blank rows out of the file, so a gap in the numbers ends a table.
            if number > last + 1:
                flush()
            last = number
            cells = []
            for cell in row.findall(SHEET + 'c'):
                letters = re.match(r'[A-Z]+', cell.get('r') or '')
                index = 0
                for letter in letters[0] if letters else '':
                    index = index * 26 + ord(letter) - 64
                while index and len(cells) < min(index, 60) - 1:
                    cells.append('')
                value = cell.find(SHEET + 'v')
                if cell.get('t') == 'inlineStr':
                    text = ''.join(t.text or '' for t in cell.iter(SHEET + 't'))
                else:
                    text = (value.text or '') if value is not None else ''
                    if cell.get('t') == 's' and text.isdigit() and int(text) < len(shared):
                        text = shared[int(text)]
                cells.append(text.strip())
            if any(cells):
                table.append(cells)
            else:
                flush()
        flush()
    return blocks


def read_pdf(data):
    import pdfplumber
    from pdfplumber.utils.exceptions import PdfminerException
    try:
        document = pdfplumber.open(io.BytesIO(data))
    except (PdfminerException, ValueError, KeyError, TypeError) as exc:
        raise ValueError('This PDF is damaged or password protected. Save it again without a password.') from exc
    pages = []
    with document:
        if len(document.pages) > MAX_PAGES:
            raise ValueError(f'This PDF has more than {MAX_PAGES} pages. Upload only the API sections.')
        for number, page in enumerate(document.pages, 1):
            tables = page.find_tables()
            def outside(item):
                x, y = (item['x0'] + item['x1']) / 2, (item['top'] + item['bottom']) / 2
                return not any(t.bbox[0] <= x <= t.bbox[2] and t.bbox[1] <= y <= t.bbox[3] for t in tables)
            items = []
            for line in page.filter(lambda o: o['object_type'] != 'char' or outside(o)).extract_text_lines(return_chars=True):
                chars = line['chars']
                size = sorted(c['size'] for c in chars)[len(chars) // 2]
                bold = sum('bold' in c['fontname'].lower() for c in chars) > len(chars) / 2
                mono = bool(re.search(r'(?i)courier|mono|consol|menlo', chars[0]['fontname']))
                items.append((line['top'], 'line', (line['text'], round(size, 1), bold, mono)))
            for table in tables:
                items.append((table.bbox[1], 'table', [[cell or '' for cell in row] for row in table.extract()]))
            pages.append((number, page.height, sorted(items, key=lambda item: item[0])))
            page.close()
    # Samples are often printed smaller than the prose, so they must not define the body size.
    sizes = Counter(value[1] for _, _, items in pages for _, kind, value in items if kind == 'line' and not value[3] for _ in value[0]) or \
        Counter(value[1] for _, _, items in pages for _, kind, value in items if kind == 'line' for _ in value[0])
    if not sizes and not any(kind == 'table' for _, _, items in pages for _, kind, _ in items):
        raise ValueError('This PDF has no readable text, so it is probably scanned. Upload the original Word, Excel or text PDF.')
    body = sizes.most_common(1)[0][0] if sizes else 10
    def edge(top, height):
        return top < height * .08 or top > height * .91
    # Running headers and footers would otherwise land in the middle of a payload.
    repeated = Counter(re.sub(r'\d+', '#', value[0]) for _, height, items in pages
                       for top, kind, value in items if kind == 'line' and edge(top, height))
    blocks = []
    for number, height, items in pages:
        for top, kind, value in items:
            if kind == 'table':
                previous = blocks[-1] if blocks else None
                # A table that continues on the next page repeats no header row.
                if previous and previous.kind == 'table' and previous.page == number - 1 and previous.rows and value and \
                        len(previous.rows[0]) == len(value[0]):
                    previous.rows.extend(value[1:] if value[0] == previous.rows[0] else value)
                    previous.page = number
                else:
                    blocks.append(Block('table', rows=value, page=number))
                continue
            text, size, bold, mono = value
            if edge(top, height) and (repeated[re.sub(r'\d+', '#', text)] > 1 or re.fullmatch(r'(?i)(page\s*)?\d+(\s*(of|/)\s*\d+)?', text.strip())):
                continue
            heading = not mono and len(text) < 90 and not re.search(r'[{}<>"]|://|[.;,]\s*$', text) and (
                size > body * 1.08 or (bold and not re.search(r'[:;,]', text)))
            blocks.append(Block('heading' if heading else 'text', text, page=number))
    return blocks


def read_text(data):
    for encoding in ('utf-8-sig', 'utf-16' if data[:2] in (b'\xff\xfe', b'\xfe\xff') else 'cp1252'):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError('This text file uses an unsupported encoding. Save it as UTF-8.')
    blocks = []
    for line in text.splitlines():
        if line.strip().startswith('```'):
            continue
        match = re.match(r'\s{0,3}#{1,6}\s+(.+)', line)
        cells = re.fullmatch(r'\s*\|(.+)\|\s*', line)
        if cells:
            row = [cell.strip().strip('`*') for cell in cells[1].split('|')]
            if all(re.fullmatch(r':?-{2,}:?', cell) for cell in row):
                continue
            if blocks and blocks[-1].kind == 'table':
                blocks[-1].rows.append(row)
            else:
                blocks.append(Block('table', rows=[row]))
        elif line.strip():
            blocks.append(Block('heading', match[1]) if match else Block('text', line))
    return blocks


def read(filename, data):
    """Return (kind, blocks or raw text) for a supported document."""
    if not data:
        raise ValueError('This file is empty.')
    if len(data) > MAX_BYTES:
        raise ValueError('Upload a document of at most 10 MB.')
    extension = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if data[:5] == b'%PDF-':
        return 'pdf', read_pdf(data)
    if data[:4] == b'PK\x03\x04' and extension in ('docx', 'xlsx', 'xlsm', 'docm'):
        return ('docx', read_docx(data)) if extension.startswith('doc') else ('xlsx', read_xlsx(data))
    if data[:4] == b'\xd0\xcf\x11\xe0':
        raise ValueError('This is an old or password-protected Office file. Save it as .docx or .xlsx without a password.')
    if extension in ('json', 'yaml', 'yml', 'txt', 'md', 'xml', 'wsdl', 'postman_collection'):
        return extension, read_text(data)
    raise ValueError('Upload a PDF, Word (.docx), Excel (.xlsx), Postman, OpenAPI, or text file.')
