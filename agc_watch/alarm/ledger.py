"""实时事件和按日重读共用的确认规则。这里只处理数据，不发送通知。"""

from collections import deque

from ..evidence import EvidenceError


def ack_key(ev):
    return (ev.get('scope') or ev.get('scope_label', ''), ev.get('task_id', ''),
            ev.get('kind', ''), ev.get('incident', ''))


def _legacy_match(pending, ev):
    # 老日志没有任务 ID；只匹配动作之前、同来源同名且说明唯一的旧行。
    text = ev['text'].partition('：')[2].strip()
    matches = [k for k, item in pending.items()
               if k[3].startswith('legacy:') and k[0] == ev['scope_label']
               and item['ev']['task'] == ev['task'] and item['ev']['text'] == text]
    if len(matches) == 1:
        del pending[matches[0]]


def _is_replay(ev):
    return ev.get('scope_label') == '回放演练' or ev.get('source') == 'replay'


def apply_event(pending, acked, ev):
    """恢复不代替人工确认；确认只抑制同轮次尚未恢复的重复弹窗。"""
    if _is_replay(ev):
        return
    action = ev.get('action')
    if action == 'legacy_ack':
        _legacy_match(pending, ev)
        return
    key = ack_key(ev)
    if not key[3]:
        return
    if ev['level'] == '严重':
        if key in acked:
            return
        if action == 'open':
            # 重新开采或重配时，不一定有上一轮的恢复事件。
            acked.difference_update({k for k in acked if k[:3] == key[:3]})
        previous = pending.pop(key, None)
        latest = dict(ev)
        if previous and not latest.get('shot'):
            latest['shot'] = previous['ev'].get('shot', '')
        pending[key] = {'ev': latest, 'n': previous['n'] + 1 if previous else 1,
                        'state': '待确认'}
    elif action == 'recover' and ev['level'] == '恢复':
        acked.discard(key)
        if key in pending:
            pending[key]['state'] = '已恢复'
    elif action == 'ack' and ev['level'] == '信息':
        item = pending.pop(key, None)
        if (not item or item['state'] != '已恢复') and not key[3].startswith('legacy:'):
            acked.add(key)


def restore(store, limit=200):
    """普通日志仅显示今日末尾；确认状态独立重放仍保留的日文件。"""
    pending, acked = {}, set()
    confirmed, recovered = set(), set()
    today = store.today()
    recent = deque(maxlen=limit)
    incomplete = False
    try:
        days = store.days()
    except (OSError, EvidenceError):
        days, incomplete = [], True
    for day in reversed(days):
        try:
            for ev in store.iter_day(day):
                apply_event(pending, acked, ev)
                if day == today:
                    recent.append(ev)
                # 回拨跨日时，确认或恢复所在的文件可能先于首报读到。
                incident = ev.get('incident')
                if not incident or incident.startswith('legacy:') or _is_replay(ev):
                    continue
                if ev.get('action') == 'ack' and ev['level'] == '信息':
                    confirmed.add(ack_key(ev))
                elif ev.get('action') == 'recover' and ev['level'] == '恢复':
                    recovered.add(ack_key(ev))
        except (OSError, EvidenceError):
            incomplete = True
    # 同轮次确认和恢复均不可逆；旧日志仍只按原写入顺序配对。
    for key in confirmed.intersection(pending):
        del pending[key]
        acked.add(key)
    acked.difference_update(recovered)
    for key in recovered.intersection(pending):
        pending[key]['state'] = '已恢复'
    return pending, acked, deque(recent, maxlen=500), incomplete
