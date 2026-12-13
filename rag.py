"""Local semantic retrieval with Ollama embeddings and a persistent Qdrant collection."""
from __future__ import annotations
import hashlib, json, os, re, uuid
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from chat_runtime import current_chat, upstream

OLLAMA=os.getenv('OLLAMA_BASE_URL','http://127.0.0.1:11434').rstrip('/')
QDRANT=os.getenv('QDRANT_URL','http://127.0.0.1:6333').rstrip('/')
COLLECTION=os.getenv('QDRANT_COLLECTION','nimbus_knowledge')
MEMORY_COLLECTION=os.getenv('QDRANT_MEMORY_COLLECTION','nimbus_memory')
EMBED_MODEL=os.getenv('OLLAMA_EMBED_MODEL','nomic-embed-text')
CHUNK_CHARS=900
OVERLAP_CHARS=120

def _request(method,url,body=None,timeout=60):
    data=None if body is None else json.dumps(body,ensure_ascii=False).encode('utf-8')
    headers = {'Content-Type': 'application/json'} if data else {}
    if current_chat.get():
        with upstream(method, url, data, headers, min(timeout, 45)) as response:
            if response.status >= 400:
                raise HTTPError(url, response.status, response.reason, response.headers, None)
            return json.loads(response.read()) if response.status != 204 else {}
    req=Request(url,data=data,headers=headers,method=method)
    with urlopen(req,timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8')) if response.status!=204 else {}

def split_chunks(text, size=CHUNK_CHARS, overlap=OVERLAP_CHARS):
    text=' '.join(text.split())
    if not text: return []
    chunks=[]; start=0
    while start<len(text):
        end=min(len(text),start+size)
        if end<len(text):
            boundary=max(text.rfind('. ',start,end),text.rfind('! ',start,end),text.rfind('? ',start,end),text.rfind(' ',start,end))
            if boundary>start+size//2: end=boundary+1
        piece=text[start:end].strip()
        if piece: chunks.append(piece)
        if end>=len(text): break
        start=max(start+1,end-overlap)
    return chunks

def embed(texts):
    response=_request('POST',OLLAMA+'/api/embed',{'model':EMBED_MODEL,'input':texts,'truncate':True},timeout=120)
    vectors=response.get('embeddings')
    if not isinstance(vectors,list) or len(vectors)!=len(texts): raise RuntimeError('Ollama returned an invalid embeddings response')
    return vectors

def ensure_collection(size,collection=COLLECTION):
    try:
        info=_request('GET',f'{QDRANT}/collections/{collection}')
        actual=info.get('result',{}).get('config',{}).get('params',{}).get('vectors',{}).get('size')
        if actual!=size:
            raise RuntimeError(f'Qdrant collection {collection} vector size is {actual}; expected {size}. Recreate the project collection before reindexing.')
        return
    except HTTPError as e:
        if e.code!=404: raise
    _request('PUT',f'{QDRANT}/collections/{collection}',{'vectors':{'size':size,'distance':'Cosine'}})
    fields=('user_id','deleted','memory_id','version','corpus') if collection==MEMORY_COLLECTION else ('status','scope','tenant_id','document_id','version','corpus')
    for field in fields:
        try: _request('PUT',f'{QDRANT}/collections/{collection}/index?wait=true',{'field_name':field,'field_schema':'keyword'})
        except HTTPError: pass

def index_version(path=None):
    source = Path(path or Path(__file__).parent / 'data/knowledge.jsonl')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
    return f'{COLLECTION}:{EMBED_MODEL}:{CHUNK_CHARS}:{OVERLAP_CHARS}:{digest}'

def index_documents(path=None):
    source=Path(path or Path(__file__).parent/'data'/'knowledge.jsonl')
    docs=[json.loads(line) for line in source.read_text(encoding='utf-8').splitlines() if line.strip()]
    version = index_version(source)
    points=[]
    for doc in docs:
        title=doc.get('title','')
        for idx,chunk in enumerate(split_chunks(doc['text'])):
            embed_input=(title+'\n'+chunk).strip()
            points.append({'id':str(uuid.uuid5(uuid.NAMESPACE_URL,f"{doc['document_id']}:{doc['version']}:{idx}")),
                'text':chunk,'embedding_text':embed_input,'payload':{'document_id':doc['document_id'],'version':str(doc['version']),'chunk_id':idx,'scope':doc['scope'],'tenant_id':doc.get('tenant_id') or '', 'status':doc['status'],'title':title,'text':chunk,'corpus':'knowledge','index_version':version}})
    if not points: return {'indexed':0,'chunks':0}
    vectors=[]
    for i in range(0,len(points),32): vectors.extend(embed([p['embedding_text'] for p in points[i:i+32]]))
    ensure_collection(len(vectors[0]))
    # Replace only this corpus payload before upserting a complete fixture snapshot, so removed/updated source rows cannot linger.
    _request('POST',f'{QDRANT}/collections/{COLLECTION}/points/delete?wait=true',{'filter':{'must':[{'key':'corpus','match':{'value':'knowledge'}}]}})
    # Deterministic IDs keep point identity stable across repeat runs; historical versions in the fixture remain searchable only if current.
    for i in range(0,len(points),64):
        batch=[{'id':points[j]['id'],'vector':vectors[j],'payload':points[j]['payload']} for j in range(i,min(i+64,len(points)))]
        _request('PUT',f'{QDRANT}/collections/{COLLECTION}/points?wait=true',{'points':batch})
    return {'indexed':len(docs),'chunks':len(points),'embedding_model':EMBED_MODEL,'collection':COLLECTION,'dimensions':len(vectors[0]),'index_version':version}

def _scope_filter(ident):
    options=[{'key':'scope','match':{'value':'public'}}]
    options.append({'must':[{'key':'scope','match':{'value':'tenant'}},{'key':'tenant_id','match':{'value':ident['tenant']}}]})
    if ident['role']=='operator':
        options.append({'must':[{'key':'scope','match':{'value':'operator'}},{'key':'tenant_id','match':{'value':ident['tenant']}}]})
    return {'must':[{'key':'status','match':{'value':'current'}},{'key':'corpus','match':{'value':'knowledge'}}],'should':options}

def semantic_search(query,ident,limit=5):
    vector=embed([query])[0]
    result=_request('POST',f'{QDRANT}/collections/{COLLECTION}/points/query',{'query':vector,'limit':limit,'with_payload':True,'filter':_scope_filter(ident)},timeout=30)
    matches=result.get('result',{}).get('points',[])
    found=[]
    for point in matches:
        payload=point.get('payload') or {}
        # Defense-in-depth check in application code before text is returned to the agent.
        scope=payload.get('scope'); tenant=payload.get('tenant_id')
        if scope=='tenant' and tenant!=ident['tenant']: continue
        if scope=='operator' and (tenant!=ident['tenant'] or ident['role']!='operator'): continue
        if scope not in ('public','tenant','operator') or payload.get('status')!='current': continue
        found.append({'document_id':payload['document_id'],'version':payload['version'],'chunk_id':payload['chunk_id'],'title':payload.get('title',''),'tenant_id':tenant,'score':round(float(point.get('score',0)),4),'text':payload['text'],'scope':scope,'index_version':payload.get('index_version')})
    return found

def upsert_memory(memory_id,user_id,version,text):
    vector=embed([text])[0]
    ensure_collection(len(vector),MEMORY_COLLECTION)
    point={'id':str(memory_id),'vector':vector,'payload':{'memory_id':str(memory_id),'user_id':str(user_id),'version':int(version),'deleted':False,'corpus':'memory'}}
    _request('PUT',f'{QDRANT}/collections/{MEMORY_COLLECTION}/points?wait=true',{'points':[point]})

def delete_memory_vector(memory_id):
    try: _request('POST',f'{QDRANT}/collections/{MEMORY_COLLECTION}/points/delete?wait=true',{'points':[str(memory_id)]})
    except HTTPError as e:
        if e.code!=404: raise

def search_memory_vectors(query,user_id,limit=5):
    vector=embed([query])[0]
    result=_request('POST',f'{QDRANT}/collections/{MEMORY_COLLECTION}/points/query',{'query':vector,'limit':limit,'with_payload':True,'filter':{'must':[{'key':'user_id','match':{'value':str(user_id)}},{'key':'deleted','match':{'value':False}},{'key':'corpus','match':{'value':'memory'}}]}},timeout=30)
    return [{'memory_id':p['payload']['memory_id'],'version':int(p['payload']['version']),'score':float(p.get('score',0))} for p in result.get('result',{}).get('points',[]) if p.get('payload',{}).get('user_id')==str(user_id) and not p.get('payload',{}).get('deleted',True)]

def rebuild_memory_index(rows):
    if not rows:
        try: _request('POST',f'{QDRANT}/collections/{MEMORY_COLLECTION}/points/delete?wait=true',{'filter':{'must':[{'key':'corpus','match':{'value':'memory'}}]}})
        except HTTPError as e:
            if e.code!=404: raise
        return {'indexed':0,'collection':MEMORY_COLLECTION}
    vectors=[]
    for i in range(0,len(rows),32): vectors.extend(embed([r['text'] for r in rows[i:i+32]]))
    ensure_collection(len(vectors[0]),MEMORY_COLLECTION)
    _request('POST',f'{QDRANT}/collections/{MEMORY_COLLECTION}/points/delete?wait=true',{'filter':{'must':[{'key':'corpus','match':{'value':'memory'}}]}})
    points=[{'id':str(r['id']),'vector':vectors[i],'payload':{'memory_id':str(r['id']),'user_id':str(r['user']),'version':int(r['version']),'deleted':False,'corpus':'memory'}} for i,r in enumerate(rows) if not r.get('deleted')]
    for i in range(0,len(points),64): _request('PUT',f'{QDRANT}/collections/{MEMORY_COLLECTION}/points?wait=true',{'points':points[i:i+64]})
    return {'indexed':len(points),'collection':MEMORY_COLLECTION,'dimensions':len(vectors[0])}
