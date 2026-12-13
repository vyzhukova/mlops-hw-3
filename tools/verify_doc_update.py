"""Temporarily change a copy of one document, verify reindexing, then restore baseline corpus."""
import json, tempfile
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from rag import index_documents, semantic_search

root=Path(__file__).resolve().parents[1]
source=root/'data'/'knowledge.jsonl'
original=[json.loads(line) for line in source.read_text(encoding='utf-8').splitlines() if line.strip()]
experiment=[]
for doc in original:
    if doc['document_id']=='upload_limits' and str(doc['version'])=='2':
        old={**doc,'status':'obsolete'}
        new={**doc,'version':99,'status':'current','title':'Temporary index update check','text':'Temporary test rule: Team upload limit is 2048 MiB. Marker NIMBUS-INDEX-UPDATE-937.'}
        experiment.extend([old,new])
    else: experiment.append(doc)
if len(experiment)==len(original): raise RuntimeError('Expected upload_limits version 2 in fixture.')

tmp=Path(tempfile.gettempdir())/'mlops-hw3-knowledge-update.jsonl'
try:
    tmp.write_text('\n'.join(json.dumps(d,ensure_ascii=False) for d in experiment)+'\n',encoding='utf-8')
    index_documents(tmp)
    hits=semantic_search('NIMBUS-INDEX-UPDATE-937 Team upload limit 2048 MiB',{'user':'alice','tenant':'aurora','role':'user'},10)
    matching=[x for x in hits if x['document_id']=='upload_limits']
    if not matching or any(x['version']!='99' for x in matching): raise AssertionError(f'Update test failed; matches: {[(x["document_id"],x["version"]) for x in hits]}')
    print('PASS: the updated current version is returned; old version 2 is filtered.')
finally:
    index_documents(source)
    tmp.unlink(missing_ok=True)
    print('Restored the original knowledge index.')
