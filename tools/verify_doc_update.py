"""Check that reindexing returns the new version in a private test collection."""
import json
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import rag


def main():
    source = ROOT / 'data/knowledge.jsonl'
    documents = [json.loads(line) for line in source.read_text(encoding='utf-8').splitlines() if line]
    current = next(doc for doc in documents if doc['document_id'] == 'upload_limits' and doc['status'] == 'current')
    current['status'] = 'obsolete'
    documents.append({**current, 'version': 99, 'status': 'current', 'title': 'Team upload limit update',
                      'text': 'Temporary test rule: Team upload limit is 2048 MiB. Marker NIMBUS-INDEX-UPDATE-937.'})
    original_collection = rag.COLLECTION
    rag.COLLECTION = 'nimbus_update_test_' + uuid4().hex
    with tempfile.TemporaryDirectory() as directory:
        modified = Path(directory) / 'knowledge.jsonl'
        modified.write_text('\n'.join(json.dumps(doc, ensure_ascii=False) for doc in documents), encoding='utf-8')
        try:
            rag.index_documents(source)
            rag.index_documents(modified)
            hits = rag.semantic_search('NIMBUS-INDEX-UPDATE-937 Team upload limit 2048 MiB',
                                       {'user': 'alice', 'tenant': 'aurora', 'role': 'user'}, 10)
            versions = {doc['version'] for doc in hits if doc['document_id'] == 'upload_limits'}
            if versions != {'99'}:
                raise AssertionError(f'Expected only version 99, got {versions}')
            print('PASS: updated version 99 is returned and past versions are filtered.')
        finally:
            try:
                rag._request('DELETE', f'{rag.QDRANT}/collections/{rag.COLLECTION}')
            except rag.HTTPError as error:
                if error.code != 404:
                    raise
            finally:
                rag.COLLECTION = original_collection


if __name__ == '__main__':
    main()
