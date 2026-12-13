import argparse, concurrent.futures, json, statistics, time, urllib.request, uuid
p=argparse.ArgumentParser(); p.add_argument('--config',default='baseline'); p.add_argument('--concurrency',type=int,default=4); a=p.parse_args()
def one(_):
 req=urllib.request.Request('http://localhost:8000/chat',json.dumps({'message':'Какой максимальный размер файла?','conversation_id':str(uuid.uuid4())}).encode(),{'Authorization':'Bearer token-alice','Content-Type':'application/json'})
 t=time.perf_counter()
 try: urllib.request.urlopen(req,timeout=30).read(); return time.perf_counter()-t,True
 except Exception: return time.perf_counter()-t,False
with concurrent.futures.ThreadPoolExecutor(a.concurrency) as ex: vals=list(ex.map(one,range(30)))
times=sorted(x for x,_ in vals); pct=lambda q: times[min(len(times)-1,int(q*(len(times)-1)))] if times else None
out={'config':a.config,'concurrency':a.concurrency,'count':len(vals),'successes':sum(ok for _,ok in vals),'errors':sum(not ok for _,ok in vals),'p50_seconds':pct(.5),'p95_seconds':pct(.95),'throughput_rps':len(vals)/sum(x for x,_ in vals)}
from pathlib import Path
Path('reports/results').mkdir(parents=True,exist_ok=True); Path(f'reports/results/load-{a.config}-{a.concurrency}.json').write_text(json.dumps(out,indent=2),encoding='utf-8'); print(json.dumps(out,indent=2))
