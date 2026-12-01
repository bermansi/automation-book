"""Normalize time derivatives as native OMML dots while preserving indices."""
import copy,re
from lxml import etree
M='{http://schemas.openxmlformats.org/officeDocument/2006/math}'
def text(n):return ''.join(n.itertext())
def run(t):
 r=etree.Element(M+'r');etree.SubElement(r,M+'t').text=t;return r
def dot(nodes,order):
 nodes=copy.deepcopy(nodes)
 if len(nodes)==1 and nodes[0].tag==M+'sSub':
  n=nodes[0];e=n.find(M+'e');old=list(e)
  for x in old:e.remove(x)
  e.append(dot(old,order));return n
 a=etree.Element(M+'acc');p=etree.SubElement(a,M+'accPr');etree.SubElement(p,M+'chr').set(M+'val','\u0307' if order==1 else '\u0308');etree.SubElement(a,M+'e').extend(nodes);return a
def normalize(root):
 count=0
 # Existing native dot accents must cover the letter, not its subscript.
 # Logical overbars intentionally continue to cover the complete expression.
 for acc in list(root.iter(M+'acc')):
  props=acc.find(M+'accPr');mark=props.find(M+'chr') if props is not None else None
  e=acc.find(M+'e')
  if mark is None or mark.get(M+'val') not in {'\u0307','\u0308','˙','¨'}:continue
  if e is None or len(e)!=1 or e[0].tag!=M+'sSub':continue
  indexed=e[0];base=indexed.find(M+'e')
  if base is None:continue
  inner=copy.deepcopy(acc);inner_e=inner.find(M+'e')
  for child in list(inner_e):inner_e.remove(child)
  for child in list(base):inner_e.append(copy.deepcopy(child))
  updated=copy.deepcopy(indexed);updated_base=updated.find(M+'e')
  for child in list(updated_base):updated_base.remove(child)
  updated_base.append(inner);acc.getparent().replace(acc,updated);count+=1
 for n in list(root.iter()):
  if n.tag not in {M+'sSup',M+'sSubSup'}:continue
  sup=n.find(M+'sup');base=n.find(M+'e')
  if sup is None or base is None:continue
  marks=text(sup).strip().replace('′',"'").replace('’',"'").replace('″',"''")
  if marks not in {"'","''"}:continue
  a=dot(list(base),len(marks));sub=n.find(M+'sub')
  if sub is not None:
   holder=etree.Element(M+'sSub');etree.SubElement(holder,M+'e').append(a);holder.append(copy.deepcopy(sub));a=holder
  n.getparent().replace(n,a);count+=1
 for f in list(root.iter(M+'f')):
  den=f.find(M+'den');num=f.find(M+'num')
  if den is None or num is None:continue
  d=text(den).replace(' ','')
  if d not in {'dt','dt2'}:continue
  order=1 if d=='dt' else 2;num=copy.deepcopy(num);items=list(num)
  if not items:continue
  if order==2 and items[0].tag==M+'sSup' and text(items[0])=='d2':num.remove(items[0])
  else:
   ts=list(num.iter(M+'t'))
   if not ts or not (ts[0].text or '').startswith('d'):continue
   ts[0].text=ts[0].text[1:]
  nodes=[x for x in num if text(x).strip()]
  if not nodes:
   nxt=f.getnext()
   if nxt is None or nxt.tag not in {M+'sSub',M+'d'}:continue
   nodes=[copy.deepcopy(nxt)];nxt.getparent().remove(nxt)
  f.getparent().replace(f,dot(nodes,order));count+=1
 # Primes may occupy the next Word run after an already-subscripted variable.
 for rr in list(root.iter(M+'r')):
  tt=rr.find(M+'t')
  if tt is None or not tt.text:continue
  m=re.match(r"^(['′’]{1,2}|″)(.*)$",tt.text,re.S)
  previous=rr.getprevious()
  if not m or previous is None:continue
  if previous.tag not in {M+'sSub',M+'r'}:continue
  if previous.tag==M+'r' and not re.fullmatch(r"[A-Za-zα-ωΑ-Ω]",text(previous)):continue
  rr.getparent().replace(previous,dot([previous],len(m.group(1).replace('″',"''"))))
  tt.text=m.group(2);count+=1
 pat=re.compile(r"([A-Za-zα-ωΑ-Ω])(['′’]{1,2}|″)(?=\s*(?:\(|$))")
 for r in list(root.iter(M+'r')):
  t=r.find(M+'t')
  if t is None or not t.text:continue
  matches=list(pat.finditer(t.text))
  if not matches:continue
  string=t.text;par=r.getparent();idx=par.index(r);last=0;parts=[]
  for m in matches:
   if m.start()>last:parts.append(run(string[last:m.start()]))
   parts.append(dot([run(m.group(1))],len(m.group(2).replace('″',"''"))));last=m.end();count+=1
  if last<len(string):parts.append(run(string[last:]))
  par.remove(r)
  for off,n in enumerate(parts):par.insert(idx+off,n)
 return count
