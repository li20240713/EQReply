import unittest
from unittest.mock import Mock, patch
from queue import Queue
from core import fast
import main


class ToneTests(unittest.TestCase):
    def test_tones(self):
        msgs = [('her','老同学，在哪发财呢')]
        for raw in ['{"low":"没","medium":"打工","high":"等你带我"}',
                    '["等你带我","打工","没"]']:
            result=fast.finish(msgs,None,raw)
            self.assertEqual(result['levels'],['high','medium','low'])
            self.assertEqual(result['candidates'],['等你带我','打工','没'])
            self.assertFalse(result['local'])

    def test_bad_response(self):
        for raw in ['','null','{}','["只给一条"]','oops','{"low":23}']:
            r=fast.finish([('her','谢谢')],None,raw)
            self.assertEqual(r['local'],[0,1,2])
            self.assertEqual(len(set(r['candidates'])),3)

    def test_no_slot_shift(self):
        raw='{"high":"谢谢","medium":"客气","low":"客气"}'
        r=fast.finish([('her','谢谢')],None,raw)
        self.assertEqual(r['local'],[0,2])
        self.assertEqual(r['candidates'][1],'客气')

    def test_target(self):
        r=fast.finish([('her','晚安','A'),('her','谢谢','B')],'A')
        self.assertIn('睡',r['candidates'][0])

    def test_one_request(self):
        with patch.object(fast.draft,'chat',return_value='[]') as call, patch.object(fast.draft,'_api_key',return_value='demo'):
            fast.generate([('her','晚安')],'',provider='custom_openai',model='test',base_url='https://example.org',
                          keep=20,note='',target=None,memory=None,timeout=12)
            self.assertEqual(call.call_count,1)
            self.assertTrue(call.call_args.kwargs['fast'])
            self.assertFalse(call.call_args.kwargs['thinking'])


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.job=dict(title='t', rev=1, msgs=[('her','谢谢')],target=None,keep=20,answers={},running=True,deadline=fast.BUDGET)
        self.ui=Mock()
        self.ui.current_chat.return_value='t'
        self.q=Queue()
        p=patch.multiple(main,ov=self.ui,results=self.q,state=dict(job=self.job,backfill=False),
                         chats={'t':dict(rev=1)},create=True)
        p.start()
        self.addCleanup(p.stop)

    def test_preview_timeout(self):
        value=fast.preview(self.job['msgs'],None,'{"high":"别客气呀",',20)
        self.q.put((self.job,'preview',value))
        with patch.object(main.time,'monotonic',return_value=12):
            main.process_replies()
            self.ui.show.assert_not_called()
        self.ui.preview_reply.assert_called_once_with("别客气呀")
        with patch.object(main.time,'monotonic',return_value=30.01):
            main.process_replies()
        self.assertEqual(self.ui.show.call_args.args[0]["local"],[1,2])

    def test_old_preview(self):
        self.q.put((self.job.copy(),'preview',{}))
        main.process_replies()
        self.ui.preview_reply.assert_not_called()

    def test_error_fallback(self):
        self.q.put((self.job,'error','模型响应超时'))
        main.process_replies()
        self.assertEqual(self.ui.show.call_args.args[0]["local"],[0,1,2])

    def test_late(self):
        with patch.object(main.time,'monotonic',return_value=4.49):
            main.process_replies()
            self.ui.show.assert_not_called()
        for seconds in [4.51,10,20,29.9]:
            with patch.object(main.time,'monotonic',return_value=seconds):
                main.process_replies()
                self.ui.show.assert_not_called()
        result=fast.finish(self.job['msgs'],None,'["不用谢","没事","嗯"]')
        self.q.put((self.job,'reply',result))
        with patch.object(main.time,'monotonic',return_value=29.99):
            main.process_replies()
        self.ui.offer_late.assert_not_called()
        self.ui.show.assert_called_once_with(result)
        self.ui.show.assert_called_once()

    def test_superseded(self):
        self.job['deadline']=float('inf')
        self.q.put((self.job.copy(),'reply',{}))
        main.process_replies()
        self.ui.show.assert_not_called()

    def test_already_answered(self):
        main.chats['t']['rev']=2
        self.q.put((self.job,'reply',{}))
        main.process_replies()
        self.ui.show.assert_not_called()

    def test_jev_independent(self):
        self.job['deadline']=float('inf')
        self.q.put((self.job,'reply',fast.finish(self.job['msgs'],None,'["不用谢","没事","嗯"]')))
        main.process_replies()
        self.ui.show.assert_called_once()
        self.q.put((self.job,'insight',{'best_action':{}}))
        main.process_replies()
        self.ui.update_insight.assert_called_once()
        self.ui.show.assert_called_once()
