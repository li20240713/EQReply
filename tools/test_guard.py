"""Regression checks for the four live-reply failure modes. No API calls."""
import json
import unittest
from unittest.mock import Mock,patch
from core import fast,guard
import main

GROUP=[('her','投影仪有吗','阿文'),('me','要看场地',None),('her','三楼有设备吗','阿文'),('her','午饭订几份','小乔')]


def reply(messages,values,target=None):
    return fast.finish(messages,target,json.dumps(values,ensure_ascii=False))


class ReplyChecks(unittest.TestCase):
    def test_anchor(self):
        with patch.object(fast.draft,'chat',return_value='{}') as call, patch.object(fast.draft,'_api_key',return_value='mock'):
            fast.generate(GROUP,'',provider='custom_openai',model='mock',base_url='https://example.org',
                          keep=2,note='',target='阿文',memory={'summary':'午饭订几份','relevant':['午饭']},timeout=1)
        prompt=call.call_args.args[5][0]
        self.assertIn('[最新·对方] 阿文: 三楼有设备吗',prompt)
        self.assertNotIn('午饭',prompt)
        self.assertEqual(call.call_count,1)

    def test_unknown_target(self):
        with self.assertRaises(ValueError):
            fast.finish(GROUP,'不存在')

    def test_wrong_topic(self):
        r=reply(GROUP,['订四份吧','按人数订','不知道'],'阿文')
        self.assertEqual(r['local'],[0,1,2])
        self.assertTrue(all('设备' in s for s in r['candidates']))

    def test_other_topic(self):
        rows=[('her','书看到哪儿了','A'),('her','火锅店几点关门','B')]
        r=reply(rows,['火锅店应该还开着','还没看完','没看'],'A')
        self.assertEqual(r['local'],[0])

    def test_no_deadline(self):
        rows=[('me','数据还没核完'),('her','定稿什么时候给？')]
        r=reply(rows,['再给我20分钟','我现在发您','还没核完，先发现在的版本'])
        self.assertEqual(r['local'],[0,1,2])
        self.assertNotIn('20分钟',''.join(r['candidates']))

    def test_known_time(self):
        r=reply([('me','还要20分钟'),('her','得多久')],['还要20分钟左右','还得等一阵','等等'])
        self.assertEqual(r['local'],[])

    def test_unknown_date(self):
        r=reply([('her','今天什么日子你还记得吗')],['记得，纪念日吧','已经在准备了','生日'])
        self.assertEqual(r['local'],[0,1,2])
        self.assertFalse(any('纪念日' in x for x in r['candidates']))

    def test_opposite(self):
        r=reply([('her','去不去')],['不去','可以啊','再想想'])
        self.assertEqual(r['local'],[0,1,2])
        self.assertFalse(guard.conflict(r['candidates'],guard.context([('her','去不去')],None,20)))

    def test_memory_conflict(self):
        r=reply([('her','今天什么日子')],['当然记得','记不太清了','忘了'])
        self.assertTrue(all(x=='立场冲突' for x in r['rejected'].values()))

    def test_witnessed_incident(self):
        rows=[('her','楼上有东西掉下来'),('her','就差那么一步'),('her','我手还在抖')]
        r=reply(rows,['你现在安全吗？','没伤到就好','别大惊小怪'])
        self.assertEqual(r['local'],[1,2])
        self.assertEqual(len(set(r['candidates'])),3)
        self.assertNotIn('大惊小怪',''.join(r['candidates']))

    def test_banter(self):
        r=reply([('her','今天开始减肥'),('her','先吃一点夜宵')],['哈哈那明天呢','少吃一点','哦'])
        self.assertFalse(r['local'])

    def test_wrong_recipient(self):
        ui=Mock(reply_recipient='小乔')
        ui.current_chat.return_value='班级群'
        with patch.object(main,'ov',ui,create=True), patch.object(main,'state',dict(hwnd=1,area=1,chat='班级群')), patch.object(main.settings,'reply_target',return_value=True), patch.object(main,'fill') as send:
            with self.assertRaises(RuntimeError):
                main.fill_reply('在吗')
            send.assert_not_called()
            ui.reply_recipient='阿文'
            with self.assertRaises(RuntimeError):
                main.fill_reply('在吗')
            send.assert_not_called()

class ExtraChecks(unittest.TestCase):
    def test_other_emergency_messages(self):
        from benchmark.run import cases
        for c in cases():
            r=fast.finish(c['messages'],c['target'])
            self.assertEqual(len(set(r['candidates'])),3)
            if c['scene']=='突发事件':
                self.assertNotIn('我怕理解错了，能再说说吗',r['candidates'])
                self.assertNotIn('哦',r['candidates'])

    def test_numeric_substring(self):
        r=reply([('me','此前说的是30分钟'),('her','进度呢')],['还要0分钟','还得看进度','没定'])
        self.assertEqual(r['local'],[0])

    def test_safety(self):
        r=reply([('her','客服要我共享屏幕'),('her','我还没同意')],['直接同意','别共享','开共享'])
        self.assertNotIn('直接同意',r['candidates'])
        self.assertNotIn('开共享',r['candidates'])

    def test_private_no_prefix(self):
        ui=Mock(reply_recipient=None)
        ui.current_chat.return_value='好友'
        with patch.object(main,'ov',ui,create=True), patch.object(main,'state',dict(hwnd=1,area=1,chat='好友')), patch.object(main.settings,'reply_target',return_value=False), patch.object(main,'fill') as send:
            main.fill_reply('晚安')
            send.assert_called_once_with(1,1,'晚安')
