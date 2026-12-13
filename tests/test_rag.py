import unittest
from rag import split_chunks, _scope_filter

class RagUnitTests(unittest.TestCase):
    def test_chunker_preserves_content_and_bounds_chunk_size(self):
        text=('NimbusDesk limits file uploads. ' * 100).strip()
        chunks=split_chunks(text,size=100,overlap=15)
        self.assertGreater(len(chunks),1)
        self.assertTrue(all(len(c)<=100 for c in chunks))
        self.assertTrue(all(chunks[i][-15:] in chunks[i+1] for i in range(len(chunks)-1)))
    def test_scope_filter_never_offers_other_tenant(self):
        f=_scope_filter({'tenant':'aurora','role':'user'})
        encoded=str(f)
        self.assertIn('public',encoded); self.assertIn('aurora',encoded)
        self.assertNotIn('operator',encoded); self.assertNotIn('borealis',encoded)
    def test_operator_filter_is_limited_to_same_tenant(self):
        f=_scope_filter({'tenant':'aurora','role':'operator'})
        self.assertIn('operator',str(f)); self.assertIn('aurora',str(f)); self.assertNotIn('borealis',str(f))

if __name__=='__main__': unittest.main()
