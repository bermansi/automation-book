#!/usr/bin/env python3
"""Manage active Word chapters. Changes require --apply; sources are never deleted."""
import argparse
import json
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from lxml import etree

ROOT = Path(__file__).resolve().parents[1]
W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'

def template(path, number, title):
    ns = '{' + W + '}'
    doc = etree.Element(ns+'document', nsmap={'w': W})
    body = etree.SubElement(doc, ns+'body')
    for text, style in [(f'פרק {number} {title}', 'Heading1'),
                        (f'{number}.1 שם תת הפרק', 'Heading2'),
                        (f'{number}.1.1', 'Heading3')]:
        p = etree.SubElement(body, ns+'p'); props = etree.SubElement(p, ns+'pPr')
        etree.SubElement(props, ns+'pStyle').set(ns+'val', style)
        etree.SubElement(props, ns+'bidi').set(ns+'val', '1')
        etree.SubElement(etree.SubElement(p, ns+'r'), ns+'t').text = text
    # An empty question is deliberately a draft: no invented question/solution is published.
    styles = etree.Element(ns+'styles', nsmap={'w': W})
    for i in range(1, 4):
        st = etree.SubElement(styles, ns+'style', {ns+'type':'paragraph', ns+'styleId':f'Heading{i}'})
        etree.SubElement(st, ns+'name').set(ns+'val', f'heading {i}')
        pr=etree.SubElement(st,ns+'pPr');etree.SubElement(pr,ns+'outlineLvl').set(ns+'val',str(i-1))
    types='''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>'''
    rel='http://schemas.openxmlformats.org/package/2006/relationships'
    with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml',types)
        z.writestr('_rels/.rels',f'<Relationships xmlns="{rel}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr('word/document.xml',etree.tostring(doc,xml_declaration=True,encoding='utf-8'))
        z.writestr('word/styles.xml',etree.tostring(styles))
        z.writestr('word/_rels/document.xml.rels',f'<Relationships xmlns="{rel}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['list','add','remove'])
    p.add_argument('--folder',type=Path,default=ROOT/'private-source/chapters')
    p.add_argument('--number');p.add_argument('--title');p.add_argument('--source',type=Path)
    p.add_argument('--template',action='store_true');p.add_argument('--apply',action='store_true')
    a=p.parse_args();folder=a.folder.resolve();manifest=folder/'chapters.json'
    if manifest.exists():
        config=json.loads(manifest.read_text(encoding='utf-8'))
    else:
        config={'chapters':[{'number':m.group(1),'file':f.name} for f in sorted(folder.glob('chapter-*.docx')) if (m:=re.fullmatch(r'chapter-([1-9]\d*)\.docx',f.name))]}
    items=config['chapters']
    numbers=[str(x['number']) for x in items]
    if len(numbers)!=len(set(numbers)):p.error('Duplicate active chapter numbers')
    if a.action=='list':
        print(json.dumps(config,ensure_ascii=False,indent=2));return
    if not a.number or not re.fullmatch(r'[1-9]\d*',a.number):p.error('--number must be a positive integer')
    if a.action=='remove':
        if a.number not in numbers:p.error('Chapter is not active')
        if len(items)==1:p.error('Cannot remove the last active chapter')
        affected=[x for x in items if str(x['number'])==a.number]
        print('Deactivate chapter:',json.dumps(affected,ensure_ascii=False))
        public=ROOT/'docs/assets/book-data.js'
        if public.exists():
            data=json.loads(public.read_text(encoding='utf-8').removeprefix('window.BOOK_DATA = ').rstrip('; \n'))
            print('Questions removed from the next build:',', '.join(q['number'] for q in data['exercises'] if q['number'].split('.')[0]==a.number) or '(none in current site)')
        config['chapters']=[x for x in items if str(x['number'])!=a.number]
    else:
        if a.number in numbers:p.error('Chapter is already active; replace its Word file to update it')
        if bool(a.source)==bool(a.template):p.error('Choose --source FILE or --template')
        if a.template and not a.title:p.error('--template requires --title')
        destination=folder/f'chapter-{a.number}.docx'
        if destination.exists():p.error('Source already exists (possibly inactive); preserve it and choose a different chapter number or restore its manifest entry')
        if a.source:
            if not a.source.is_file():p.error('Source not found')
            with zipfile.ZipFile(a.source) as z:
                root=etree.fromstring(z.read('word/document.xml'))
                headings=[''.join(el.itertext()).strip() for el in root.findall('.//{'+W+'}p')]
                chapter_headings=[re.match(r'^פרק\s+([1-9]\d*)\b', t) for t in headings]
                ids=[m.group(1) for m in chapter_headings if m]
                if ids != [a.number]:p.error('Source must contain exactly one chapter heading with the requested number')
        config['chapters'].append({'number':a.number,'file':destination.name})
        config['chapters'].sort(key=lambda x:int(x['number']))
        print('Add active chapter:',a.number,'->',destination.name)
    if not a.apply:
        print('PREVIEW ONLY. Review the change, then repeat with --apply.');return
    folder.mkdir(parents=True,exist_ok=True)
    if a.action=='add':
        if a.template:template(destination,a.number,a.title)
        else:shutil.copy2(a.source,destination)
    # Manifest is updated atomically. Removed sources remain private and inactive.
    with tempfile.NamedTemporaryFile(mode='w',dir=folder,encoding='utf-8',delete=False) as f:
        json.dump(config,f,ensure_ascii=False,indent=2);f.write('\n');temp=Path(f.name)
    temp.replace(manifest)
    print('Saved. Existing chapter numbers are unchanged. Rebuild, validate and review before publishing.')
    if a.template:print('Fill the draft in Word: question text, a separate פתרון paragraph, then its solution. Add Heading2/Heading3 sections/questions as needed. The empty template cannot be published.')

if __name__=='__main__':main()
