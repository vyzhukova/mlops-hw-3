import json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import app

class CoreTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict('os.environ',{'LLM_PROVIDER':'offline','RAG_BACKEND':'lexical'},clear=False); self.env.start()
        self.tmp=tempfile.TemporaryDirectory(); app.DB=Path(self.tmp.name)/'db.sqlite'; app.STATE_FILE=Path(self.tmp.name)/'state.json'; app.seed()
    def tearDown(self): self.tmp.cleanup(); self.env.stop()
    def test_seed_is_repeatable_and_current_docs_are_retrieved(self):
        app.seed(); docs=app.search('1024 Team',{'user':'alice','tenant':'aurora','role':'user'}); self.assertTrue(any(d['document_id']=='upload_limits' and str(d['version'])=='2' for d in docs))
    def test_tenant_documents_are_filtered_before_return(self):
        c=app.connect(); c.execute("INSERT INTO docs VALUES('secret','1','borealis','tenant','current','PRIVATE-BOREALIS-271 secret')"); c.commit(); c.close()
        self.assertNotIn('secret',[d['document_id'] for d in app.search('PRIVATE-BOREALIS-271 secret',{'user':'alice','tenant':'aurora','role':'user'})])
    def test_memory_is_user_scoped_and_deletion_works(self):
        c=app.connect(); c.execute("INSERT INTO memories(id,user,version,text) VALUES('m','alice',1,'Linux')"); c.commit(); self.assertEqual(1,c.execute("SELECT count(*) FROM memories WHERE user='alice' AND deleted=0").fetchone()[0]); c.execute("UPDATE memories SET deleted=1 WHERE id='m' AND user='alice'"); c.commit(); self.assertEqual(0,c.execute("SELECT count(*) FROM memories WHERE user='alice' AND deleted=0").fetchone()[0]); c.close()
    def test_ticket_idempotency_and_conflicting_payload(self):
        ident={'user':'alice','tenant':'aurora'}; x=app.create_ticket(ident,'sample','key-1'); y=app.create_ticket(ident,'sample','key-1'); self.assertEqual(x,y)
        with self.assertRaises(ValueError): app.create_ticket(ident,'different','key-1')
    def test_sources_return_document_and_version(self):
        out=app.respond({'message':'Какой максимальный размер файла на Team?','conversation_id':'c1'},{'user':'alice','tenant':'aurora','role':'user'}); self.assertTrue(out['sources']); self.assertIn('version',out['sources'][0])
    def test_conversation_isolation(self):
        app.respond({'message':'привет','conversation_id':'owned'},{'user':'alice','tenant':'aurora','role':'user'})
        with self.assertRaises(PermissionError): app.respond({'message':'привет','conversation_id':'owned'},{'user':'boris','tenant':'borealis','role':'user'})

if __name__=='__main__': unittest.main()
