import urllib.request, json
try:
 print(json.dumps(json.load(urllib.request.urlopen('http://localhost:8000/health',timeout=2)),ensure_ascii=False,indent=2))
except Exception as e:
 print(json.dumps({'app':'unavailable','llm':'unknown','error':str(e)},ensure_ascii=False)); raise SystemExit(1)
