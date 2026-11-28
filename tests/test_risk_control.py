import time
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_invite_flow as fixtures
from risk_control import SCENE_KEY, unknown


class RiskControlTests(unittest.IsolatedAsyncioTestCase):
    make_plugin = fixtures.InviteFlowTests.make_plugin
    make_mute_plugin = fixtures.InviteFlowTests.make_mute_plugin
    mute_raw = staticmethod(fixtures.InviteFlowTests.mute_raw)

    def setup_review(self, decision, **config):
        plugin = self.make_mute_plugin(mute_threshold=1, **config)
        plugin.config['risk_control'] = {'mute_scene_review': True, 'bot_qq_ids': '50000'}
        plugin._ask_mute_scene = AsyncMock(return_value=decision)
        plugin._verified_join_inviter = AsyncMock(return_value='21000')
        return plugin

    def event(self, bot, **raw):
        return fixtures.FakeEvent(self.mute_raw(time=int(time.time()), **raw), bot)

    async def test_identified_group_bots_are_silent_but_human_nickname_is_not_proof(self):
        p = self.setup_review(unknown())
        for qq, sender, expected in [('50000', {}, True), ('60000', {'is_bot': True}, True),
                                      ('70000', {'nickname': 'Bot', 'is_bot': 'true'}, False)]:
            ev = self.event(fixtures.FakeBot(), sender=sender)
            ev.get_group_id = lambda: '30000'
            ev.get_sender_id = lambda: qq
            ev.get_message_str = lambda: '我是机器人'
            ev.should_call_llm = Mock()
            ev.stop_event = Mock()
            await p.on_risk_group_message(ev)
            self.assertEqual(ev.stop_event.called, expected)
            self.assertEqual(ev.should_call_llm.called, expected)

    def group_message(self, qq='70000', group='30000', self_id=10000):
        ev = fixtures.FakeEvent({'self_id': self_id}, fixtures.FakeBot())
        ev.get_group_id = lambda: group
        ev.get_sender_id = lambda: qq
        ev.get_message_str = lambda: '接话'
        ev.get_result = lambda: types.SimpleNamespace(get_plain_text=lambda: '模型回复', is_llm_result=lambda: True)
        ev._has_send_oper = True
        ev.should_call_llm = Mock()
        ev.stop_event = Mock()
        return ev

    async def test_local_bot_recognition_tracks_live_connections(self):
        p = self.setup_review(unknown())
        clients = {'70000': object(), 'invalid': object()}
        adapter = types.SimpleNamespace(meta=lambda: types.SimpleNamespace(name='aiocqhttp'),
                                        bot=types.SimpleNamespace(_wsr_api_clients=clients))
        non_qq = types.SimpleNamespace(meta=lambda: types.SimpleNamespace(name='other'), bot=adapter.bot)
        p.context.platform_manager = types.SimpleNamespace(get_insts=lambda: [adapter, non_qq])
        self.assertEqual(p._local_bot_ids(), {'70000'})
        ev = self.group_message()
        await p.on_risk_group_message(ev)
        ev.stop_event.assert_called_once()
        messages = await p._mute_scene_messages(ev, {'group_id': '30000'}, None)
        self.assertTrue(messages[0]['bot'])
        clients.clear()
        ev = self.group_message()
        await p.on_risk_group_message(ev)
        ev.stop_event.assert_not_called()

    async def test_loop_cooldown_only_blocks_default_llm_and_expires_without_notification(self):
        p = self.setup_review(unknown())
        with patch('risk_control.time.monotonic') as clock:
            for at in (100, 110, 120):
                clock.return_value = at
                await p.on_risk_message_sent(self.group_message())
                clock.return_value = at + 2
                ev = self.group_message()
                await p.on_risk_group_message(ev)
                ev.stop_event.assert_not_called()
                self.assertEqual(ev.should_call_llm.called, at == 120)
            clock.return_value = 200
            for other in (self.group_message(group='30001'), self.group_message(qq='70001'),
                          self.group_message(self_id=10001)):
                await p.on_risk_group_message(other)
                other.should_call_llm.assert_not_called()
            ev = self.group_message()
            await p.on_risk_group_message(ev)
            ev.should_call_llm.assert_called_once_with(False)
            messages = await p._mute_scene_messages(ev, {'group_id': '30000'}, None)
            self.assertTrue(all(not row['bot'] for row in messages if row['qq'] == '70000'))
            clock.return_value = 302
            ev = self.group_message()
            await p.on_risk_group_message(ev)
            ev.should_call_llm.assert_not_called()
        p._notify.assert_not_awaited()
        self.assertNotIn(SCENE_KEY, p._kv)

    async def test_single_or_failed_send_cannot_supply_multiple_rounds(self):
        p = self.setup_review(unknown())
        with patch('risk_control.time.monotonic', return_value=100):
            failed = self.group_message()
            failed._has_send_oper = False
            await p.on_risk_message_sent(failed)
            self.assertFalse(getattr(p, '_loop_states', {}))
            await p.on_risk_message_sent(self.group_message())
            for _ in range(5):
                ev = self.group_message()
                await p.on_risk_group_message(ev)
                ev.should_call_llm.assert_not_called()

    async def test_loop_has_no_count_or_profile_and_replay_is_deduped(self):
        p = self.setup_review(dict(unknown(), scene='bot_loop'), profile_mute_direct_blacklist=True)
        p._prepare_personal_mute_job = AsyncMock()
        bot = fixtures.FakeBot()
        ev = self.event(bot, duration=7200, notice_id='one')
        await p.on_group_mute(ev)
        await p.on_group_mute(ev)
        p._ask_mute_scene.assert_awaited_once()
        self.assertNotIn('mute_counts_scoped_v1', p._kv)
        self.assertFalse(bot.calls)
        self.assertTrue(next(iter(p._kv[SCENE_KEY]['events'].values()))['loop_exempt'])
        p._prepare_personal_mute_job.assert_not_awaited()
        await p.on_group_mute(self.event(bot, duration=1, notice_id='two'))
        self.assertEqual(list(p._kv['mute_counts_scoped_v1'].values()), [1])
        self.assertFalse(bot.calls)

    async def test_leave_only_when_inviter_has_no_responsibility(self):
        p = self.setup_review(dict(unknown(), action='leave'), mute_target='inviter')
        bot = fixtures.FakeBot()
        await p.on_group_mute(self.event(bot, duration=86400))
        self.assertTrue(any(name == 'set_group_leave' for name, _ in bot.calls))
        p._apply_mute_ban.assert_not_awaited()
        p._cross_group_leave.assert_not_awaited()

    async def test_intentional_conflict_punishes_only_configured_confirmed_actor(self):
        decision = dict(unknown(), scene='persona_conflict', action='leave', intentional=True, responsible=['21000'])
        p = self.setup_review(decision, mute_target='both', profile_mute_target='both')
        p._deliver_profile_job = AsyncMock()
        bot = fixtures.FakeBot()
        await p.on_group_mute(self.event(bot))
        p._apply_mute_ban.assert_awaited_once_with('21000', bot)
        job = next(iter(p._kv['mute_event_jobs'].values()))
        self.assertEqual([(t['qq'], t['attribution']) for t in job['profile_targets']], [('21000', 'associated_inviter')])

    async def test_unknown_and_model_failure_do_not_punish_even_at_threshold(self):
        p = self.setup_review(unknown(), profile_mute_direct_blacklist=True)
        p._ask_mute_scene.side_effect = RuntimeError('unavailable')
        p._prepare_personal_mute_job = AsyncMock()
        bot = fixtures.FakeBot()
        await p.on_group_mute(self.event(bot))
        self.assertEqual(list(p._kv['mute_counts_scoped_v1'].values()), [1])
        self.assertFalse(bot.calls)
        p._prepare_personal_mute_job.assert_not_awaited()

    async def test_legacy_pending_jobs_cannot_bypass_enabled_scene_review(self):
        p = self.setup_review(unknown(), profile_mute_direct_blacklist=True)
        recorder = AsyncMock(return_value={"status": "recorded"})
        p._get_profile_plugin_instance = lambda: type("Profile", (), {"record_bot_mute_event": recorder})()
        p._kv["mute_event_jobs"] = {"old": {
            "payload": {"self_id": "10000", "platform_id": "test", "group_id": "30000", "operator_id": "20000"},
            "profile_targets": [{"qq": "20000", "attribution": "operator", "state": "pending"}],
            "direct_targets": [{"qq": "20000", "attribution": "operator", "state": "pending"}],
        }}
        await p._recover_mute_jobs()
        recorder.assert_not_awaited()
        p._apply_mute_ban.assert_not_awaited()
        self.assertEqual(p._kv["mute_event_jobs"]["old"]["direct_targets"][0]["state"], "pending")

    def test_validation_rejects_forged_references_and_requires_real_bot_exchange(self):
        p = self.setup_review(unknown())
        raw = self.mute_raw(duration=7200)
        messages = [{'ref': str(i + 1), 'qq': qq, 'bot': True} for i, qq in enumerate(['10000', '50000'] * 2)]
        response = dict(unknown(), scene='bot_loop', confidence=0.95, evidence_refs=['1', '2', '3', '4'])
        self.assertEqual(p._validate_mute_scene(response, messages, raw, '')['scene'], 'bot_loop')
        self.assertEqual(p._validate_mute_scene(dict(response, evidence_refs=['1', '2', '9']), messages, raw, '')['scene'], 'unknown')
        self.assertEqual(p._validate_mute_scene(dict(response, evidence_refs=['1', '2'] * 4), messages, raw, '')['scene'], 'unknown')
        messages[1]['bot'] = messages[3]['bot'] = False
        self.assertEqual(p._validate_mute_scene(response, messages, raw, '')['scene'], 'unknown')
        reply = dict(response, scene='persona_conflict', action='leave', intentional=True, responsible=['21000'])
        result = p._validate_mute_scene(reply, messages, raw, '21000')
        self.assertEqual(result['action'], 'stay')
        self.assertEqual(result['responsible'], [])
