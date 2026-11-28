"""Replay archived decisions with Python standard library. Use either the archive or a benchmark work directory."""
import csv,hashlib,json,sys,zipfile
from pathlib import Path
p=Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).resolve().parents[1]
def load(n):return json.loads((p/n).read_text(encoding='utf-8-sig'))
if (p/'manifest.json').exists():
 for name,expected in load('manifest.json').items():
  path=p/name
  content=path.read_bytes()
  # Manifest text hashes use LF so a Windows checkout gives the same result.
  if path.suffix in ('.py','.md','.json','.csv'):content=content.replace(b'\r\n',b'\n')
  assert hashlib.sha256(content).hexdigest()==expected,name
scores,gt,criteria=load('scores.json'),load('gt_locked.json'),load('policy_locked.json')['criteria']
rows=load('rows.json');om={}
for row in rows:
 tag,arm,mode=row['sample'],row['arm'],row['mode'];sc=scores[tag][arm];truth=gt[tag]['accepted']
 keep=[i for i in range(len(sc)) if mode=='natural' or i not in truth]
 order=sorted(keep,key=lambda i:-sc[i]);tt=truth if mode=='natural' else []
 assert row['n']==len(keep) and order[:2]==[row['top'],row['second']]
 assert row['rank']==min((order.index(i)+1 for i in tt),default=None)
 a,b=order[:2];gap=sc[a]-sc[b];rule=criteria[arm]
 accept=sc[a]>=rule['score'] and gap>=rule['margin']
 outcome=('correct' if a in tt else 'wrong') if accept else 'review'
 assert abs(gap-row['gap'])<2e-6 and row['decision']==outcome;om[tag,mode,arm]=(outcome,a)
counts={}
for tag,mode in set((r['sample'],r['mode']) for r in rows):
 stage=tag.split('_')[1];aa,bb=(om[tag,mode,a] for a in ['CLS','CLS-axis'])
 both=aa[0] if aa==bb and aa[0]!='review' else 'review'
 if (p/'decisions.csv').exists():
  rr=list(csv.DictReader((p/'decisions.csv').open(encoding='utf-8-sig')));assert next(v for v in rr if v['sample']==tag and v['mode']==mode)['agreement']==both
 for arm,out in [('CLS',aa[0]),('CLS-axis',bb[0]),('agreement',both)]:
  n=counts.setdefault((mode,stage,arm),[0,0,0]);n[['correct','wrong','review'].index(out)]+=1
with zipfile.ZipFile(p/'inputs.zip') as z:
 assert z.testzip() is None
 count=0
 for k in ['2700','3000','3600']:
  r=json.loads(z.read('cli/'+k+'/results.json'));assert r['input_references_unchanged'] and r['complete']
  assert r['physical_device']=='AMD Radeon RX 7900 XT'
  for f in r['frames']:
   pref='cli/'+k+'/'+f['artifact_dir']+'/'
   assert len(f['candidates'])==sum(n.startswith(pref+'mask_') for n in z.namelist())==sum(n.startswith(pref+'cutout_') for n in z.namelist());count+=len(f['candidates'])
 assert count==746
with zipfile.ZipFile(p/'source_snapshot.zip') as z:
 for n,h in load('snapshot.json')['sha256'].items():assert hashlib.sha256(z.read(n)).hexdigest()==h
assert counts['natural','primary','CLS']==counts['natural','primary','CLS-axis']==[1,0,4]
assert counts['removed','primary','CLS']==counts['removed','primary','CLS-axis']==[0,0,5]
print('Verified all 34 arm decisions; 12 SAM3 pools; 746 masks/cutouts; 97 frozen module hashes. Counts (correct, wrong, review):')
for k,n in sorted(counts.items()):print(*k,*n)
