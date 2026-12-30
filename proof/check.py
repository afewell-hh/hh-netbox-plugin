"""Offline check of the two-host slice, without importing HNP or calling any service."""
import csv, json, re, hashlib
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET
import yaml

if not __debug__:
    raise SystemExit('Assertions required')
root=Path(__file__).resolve().parents[1]
out=root/'outputs'
def pair(u,v):
    return tuple(sorted((u,v)))
def read(path):
    return json.loads((out/path).read_text())
def unique(seq):
    seq=list(seq)
    assert len(seq)==len(set(seq))
    return set(seq)
def matches(pairs,truth):
    assert Counter(pairs)==Counter(truth), 'Wrong physical rail, plane or switch lane'
def point(spec,field):
    return tuple(spec[field]['port'].split('/',1))

# Physical specification independent of HNP selection and slot indexes.
expected={}
for p,port in [('a',0),('b',1)]:
    leaf='scaleout-plane-'+p+'-leaf-01'
    want=[]
    for host in (1,2):
        for adapter,lane in [(0,1),(4,2)]:
            want.append(pair((f'compute-{host:03}',f'scaleout-nic-{adapter}-port-{port}'),(leaf,f'E1/{host}/{lane}')))
    for cage,spine in [(33,'01'),(49,'02')]:
        for lane in (1,2):
            want.append(pair((leaf,f'E1/{cage}/{lane}'),(f'scaleout-plane-{p}-spine-{spine}',f'E1/1/{lane}')))
    expected[p]=want

truth=expected['a']+expected['b']
endpoints=unique(e for edge in truth for e in edge)
inv=read('netbox_inventory.json')
assert unique(d['name'] for d in inv['devices'])=={d for d,i in endpoints}
assert all(d['device_type']=='SN5600' for d in inv['devices'] if d['name'].startswith('scaleout-'))
ifaces={i['id']:i for i in inv['interfaces']}
assert len(ifaces)==len(inv['interfaces'])==416
unique((i['device_name'],i['name']) for i in inv['interfaces'])
modules={m['id']:m for m in inv['modules']}
assert len(modules)==len(inv['modules'])==20
ids={}
for cable in inv['cables']:
    ends=[]
    for letter in 'ab':
        t,=cable[letter+'_terminations']
        it=ifaces[t['id']]
        assert all(it[k]==t[k] for k in ['device_name','name','device_id'])
        assert it['enabled'] and it['type']=='400gbase-x-qsfpdd'
        ends.append((t['device_name'],t['name']))
    assert cable['id'] not in ids and cable['status']=='connected'
    ids[cable['id']]=tuple(ends)
matches([pair(*ends) for ends in ids.values()],truth)
with (out/'connectivity-map.csv').open(newline='') as f:
    rows=list(csv.DictReader(f))
assert unique(int(row['cable_id']) for row in rows)==set(ids)
for row in rows:
    assert tuple((row[s+'_device'],row[s+'_interface']) for s in 'ab')==ids[int(row['cable_id'])]
    assert row['status']=='connected' and int(row['plan_id'])==inv['metadata']['plan_id']
print('CSV and inventory agree on both oriented endpoints and 16 unique cable IDs, 32 unique used interfaces.')
cages=read('cage-readback.json')
catalog=json.loads((root/'inputs/catalog.json').read_text())
assert len(unique(c['optic'] for c in cages))==len(unique(c['bay_id'] for c in cages))==16
seen=[]
for c in cages:
    d=c['device']
    assert modules[c['optic']]['module_type']==catalog['optic'] and modules[c['optic']]['device_name']==d
    host=d.startswith('compute-')
    assert sorted(v['lane'] for v in c['ports'])==([0,1] if host else [1,2])
    for v in c['ports']:
        it=ifaces[v['id']]
        e=(d,v['port'])
        assert e==(it['device_name'],it['name']) and e in ids[v['cable_id']]
        seen.append(e)
        if host:
            assert c['bay']=='cage-0' and it['module_id']==c['nic_id'] and modules[c['nic_id']]['module_type']==catalog['nic']
            assert e[1]==f"{c['slot']}-port-{v['lane']}"
        else:
            assert e[1]==f"{c['bay']}/{v['lane']}"
            assert it['custom_field_data']['hedgehog_physical_port']==int(c['bay'].split('/')[1])
            assert it['custom_field_data']['hedgehog_breakout_index']==v['lane']
assert unique(seen)==endpoints
print('Readback agrees on 4 CX8 positions, 8 leaf and 4 spine cages. Each has two logical endpoints.')
for p in 'ab':
    path=out/f'wiring-scaleout-plane-{p}.yaml'
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    assert digest in (root/'logs/export.log').read_text()
    log=(root/f'logs/native-{p}.log').read_text()
    assert all(k in log for k in (digest,'includeCumulus: true','Fabricator config and wiring are valid','Generated draw.io diagram'))
    docs=list(yaml.safe_load_all(path.read_text()))
    assert len(docs)==14
    names=unique((d['kind'],d['metadata']['name']) for d in docs)
    assert all(len(n)<=62 for k,n in names)
    switches={d['metadata']['name']:d['spec'] for d in docs if d['kind']=='Switch'}
    assert len(switches)==3
    for d,s in switches.items():
        assert s['profile']=='nvidia-sn5600'
        assert s['portBreakouts']=={c['bay']:'2x400G' for c in cages if c['device']==d}
    edges=[]
    for doc in docs:
        if doc['kind']!='Connection':continue
        spec=doc['spec']
        if 'unbundled' in spec:
            ln=spec['unbundled']['link']
            edges.append(pair(point(ln,'server'),point(ln,'switch')))
        else:
            for ln in spec['fabric']['links']:
                edges.append(pair(point(ln,'leaf'),point(ln,'spine')))
    matches(edges,expected[p])
    xml=ET.parse(out/f'plane-{p}.drawio')
    labels={e.get('id'):re.sub('<[^>]*>','',e.get('label')) for e in xml.iter('UserObject')}
    vertices={d for edge in edges for d,i in edge}
    shown=[]
    for e in xml.iter('mxCell'):
        if e.get('source') in vertices or e.get('target') in vertices:
            shown.append(pair((e.get('source'),labels[e.get('id')+'_src_label']),(e.get('target'),labels[e.get('id')+'_tgt_label'])))
    matches(shown,expected[p])
    print(p,'SN5600 x3, 4 host + 4 fabric, every expanded YAML and Draw.io endpoint matched. Max name',max(len(n) for k,n in names))
    bad=list(edges)
    i,j=sorted(k for k,(x,y) in enumerate(bad) if x[0]=='compute-001')
    (x,y),(z,w)=bad[i],bad[j]
    bad[i],bad[j]=pair(x,w),pair(z,y)
    assert Counter(e for edge in bad for e in edge)==Counter(e for edge in edges for e in edge)
    try:matches(bad,expected[p])
    except AssertionError:print(p,'rejected in-memory rail 1/5 swap preserving all endpoint counts')
    else:raise AssertionError('rail swap accepted')
