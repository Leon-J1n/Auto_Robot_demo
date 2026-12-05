"""Fill the approved single-sheet XLSX with standard-library OOXML support."""
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree as ET
from zipfile import ZipFile

NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
TEMPLATE = Path(__file__).with_name('timing_template.xlsx')
MISSING = '未单独计时'


def write_report(path, cells, actions, note):
    """A (formula, cached value) pair works in Excel and in read-only previews."""
    cells = dict(cells)
    with ZipFile(TEMPLATE) as template:
        sheet = ET.fromstring(template.read('xl/worksheets/sheet1.xml'))
        data = sheet.find(NS + 'sheetData')
        tail = list(data)[34:]  # Two alternating action styles, total, note.
        for row in tail:
            data.remove(row)
        total = 35 + len(actions)
        for index in range(len(actions) + 2):
            n = 35 + index
            style = index % 2 if n < total else 2 + n - total
            row = deepcopy(tail[style])
            row.set('r', str(n))
            for cell in row:
                cell.set('r', cell.get('r').rstrip('0123456789') + str(n))
            data.append(row)
        merges = sheet.find(NS + 'mergeCells')
        for merge in merges:
            if merge.get('ref') == 'A38:D38':
                merge.set('ref', f'A{total+1}:D{total+1}')

        for n, (label, wall, plan, execution) in enumerate(actions, 35):
            cells.update({f'A{n}': label, f'B{n}': execution, f'C{n}': plan})
            if None not in (wall, plan, execution):
                cells[f'D{n}'] = (f'{wall}-SUM(B{n}:C{n})', wall - plan - execution)
            else:
                cells[f'D{n}'] = None
        cells[f'A{total}'] = f'{len(actions)} 个动作合计'
        totals = []
        for col in 'BCD':
            values = [cells[f'{col}{n}'] for n in range(35, total)]
            values = [v[1] if isinstance(v, tuple) else v for v in values]
            measured = sum(values) if None not in values else None
            totals.append(measured)
            cells[f'{col}{total}'] = (f'SUM({col}35:{col}{total-1})', measured) if actions else 0
        if None not in totals:
            cells['B28'] = (f'SUM(B{total}:D{total})', sum(totals))
        cells[f'A{total+1}'] = note
        for row in data:
            for cell in row:
                addr = cell.get('r')
                if addr not in cells:
                    continue
                value = cells.pop(addr)
                for child in list(cell):
                    cell.remove(child)
                if isinstance(value, tuple):
                    formula, value = value
                    if value is not None:
                        ET.SubElement(cell, NS+'f').text = formula
                if value is None:
                    value = MISSING
                if isinstance(value, str):
                    cell.set('t', 'inlineStr')
                    ET.SubElement(ET.SubElement(cell, NS+'is'), NS+'t').text = value
                else:
                    cell.set('t', 'n')
                    ET.SubElement(cell, NS+'v').text = str(value)
        if cells:
            raise ValueError(f'模板缺少单元格 {list(cells)}')
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, suffix='.xlsx', delete=False) as f:
            temporary = Path(f.name)
        try:
            with ZipFile(temporary, 'w') as output:
                for entry in template.infolist():
                    content = (ET.tostring(sheet, encoding='utf-8', xml_declaration=True)
                               if entry.filename == 'xl/worksheets/sheet1.xml' else template.read(entry))
                    output.writestr(entry, content)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
