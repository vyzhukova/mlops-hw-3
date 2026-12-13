"""Rebuild Qdrant memory vectors from active PostgreSQL memory records."""
import os
import sys
from pathlib import Path

os.environ.setdefault('RAG_BACKEND', 'qdrant')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app
from rag import rebuild_memory_index

c = app.connect()
rows = [dict(row) for row in c.execute(
    'SELECT id,"user",version,text,deleted FROM memories WHERE deleted=FALSE ORDER BY id'
).fetchall()]
c.close()
print(rebuild_memory_index(rows))
