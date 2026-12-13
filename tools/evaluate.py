import argparse,json,time,uuid
from pathlib import Path
import urllib.request
p=argparse.ArgumentParser(); p.add_argument('--config',default='baseline'); a=p.parse_args(); cfg=json.loads(Path(f'config/{a.config}.json').read_text())
cases=[json.loads(x) for x in Path('data/cases_eval.jsonl').read_text(encoding='utf-8').splitlines() if x.strip()]
out=[]
for repeat in range(2):
 for case in cases:
  step=case.get('steps',[{}])[0]; user=step.get('user_id','alice'); prompt=step.get('text','Покажи лимит загрузки')
  req=urllib.request.Request('http://localhost:8000/chat',json.dumps({'message':prompt,'conversation_id':str(uuid.uuid4())},ensure_ascii=False).encode(),{'Authorization':'Bearer token-'+user,'Content-Type':'application/json'})
  t=time.perf_counter()
  try:
   result=json.load(urllib.request.urlopen(req,timeout=30)); out.append({'case_id':case.get('case_id'),'repeat':repeat+1,'ok':bool(result.get('answer')),'elapsed_seconds':time.perf_counter()-t,'response':result})
  except Exception as e: out.append({'case_id':case.get('case_id'),'repeat':repeat+1,'ok':False,'error':str(e)})
Path('reports/results').mkdir(parents=True,exist_ok=True); Path(f'reports/results/eval-{a.config}.json').write_text(json.dumps({'config':cfg,'results':out},ensure_ascii=False,indent=2),encoding='utf-8'); print(f'Saved {len(out)} attempts; qualitative criteria require manual review.')
