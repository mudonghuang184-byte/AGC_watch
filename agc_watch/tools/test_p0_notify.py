# -*- coding: utf-8 -*-
"""离线检查四种协议最终发出的 HTTP 请求，所有样本均为合成数据。"""
import json
import unittest
from io import BytesIO
from unittest.mock import patch

from agc_watch.alarm.notify import Notifier, WebhookChannel, approval_key, build_text


class NotifyTests(unittest.TestCase):
    def request_body(self, kind, event):
        url = 'https://example.invalid/topic'
        channel = WebhookChannel(url, kind, approved=approval_key(url, kind))
        reply = {'topic': 'topic', 'event': 'message'} if kind == 'ntfy' else {'errcode': 0}
        response = BytesIO(json.dumps(reply).encode())
        response.getcode = lambda: 200
        with patch.object(channel, '_ensure_thread'), \
                patch.object(channel._opener, 'open', return_value=response) as post:
            self.assertTrue(channel.send(event))
            channel._post(channel._q.get_nowait())
        self.assertEqual(channel.sent, 1)
        req = post.call_args[0][0]
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(req.full_url, 'https://example.invalid/' if kind == 'ntfy' else url)
        self.assertEqual(req.header_items(), [('Content-type', 'application/json; charset=utf-8')])
        return json.loads(req.data.decode('utf-8'))

    def test_four_protocols(self):
        event = {'level': '严重', 'kind': 'state', 'task_id': 't12', 'time': '14:03:08',
                 'task': '敏感站名', 'text': '识别到屏幕原文', 'shot': 'C:/private/x.jpg',
                 'evidence': {'ocr': '值班记录'}, 'image': b'raw image'}
        original = dict(event)
        text = '【AGC 盯屏守护】严重\n时间：14:03:08\n任务 12 · 状态监测'
        self.assertEqual(build_text(event), text)
        for kind in ('wecom', 'dingtalk'):
            with self.subTest(kind=kind):
                self.assertEqual(self.request_body(kind, event),
                                 {'msgtype': 'text', 'text': {'content': text}})
        self.assertEqual(self.request_body('generic', event),
                         {'text': text, 'level': '严重', 'task': '任务 12', 'time': '14:03:08'})
        self.assertEqual(self.request_body('ntfy', event), {
            'topic': 'topic', 'title': 'AGC 盯屏守护 · 严重 · 任务 12',
            'message': text, 'priority': 5, 'tags': ['rotating_light']})
        self.assertEqual(event, original)

    @patch('agc_watch.alarm.notify.time.strftime', return_value='09:08:07')
    def test_untrusted_metadata(self, _clock):
        for task_id in ('t42\n敏感名称', 't123456789', 't１２', '自定义编号'):
            event = {'kind': '敏感类别', 'level': '严重\n敏感级别',
                     'time': '10:00:00\n敏感备注', 'task_id': task_id}
            with self.subTest(task_id=task_id):
                self.assertEqual(self.request_body('generic', event), {
                    'level': '报警', 'task': '本机监测', 'time': '09:08:07',
                    'text': '【AGC 盯屏守护】报警\n时间：09:08:07\n本机监测 · 监测异常'})
                ntfy = self.request_body('ntfy', event)
                self.assertEqual(ntfy['title'], 'AGC 盯屏守护 · 报警 · 本机监测')
                self.assertNotIn('敏感', ntfy['message'])

    def test_optional_and_test_message(self):
        event = {'level': '测试', 'kind': 'test', 'task': '本地文本', 'text': '本地文本'}
        self.assertFalse(Notifier().notify(event))
        body = self.request_body('ntfy', event)
        self.assertEqual(body['priority'], 3)
        self.assertIn('通知测试', body['message'])
        self.assertNotIn('本地文本', str(body))
