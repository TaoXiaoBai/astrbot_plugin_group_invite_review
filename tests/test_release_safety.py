import time
import types
import unittest
from unittest.mock import AsyncMock

import test_invite_flow as fixtures
from group_relations import RELATIONS_KEY
from risk_control import unknown
from test_blacklist_safety import Config


class ReleaseSafetyTests(unittest.IsolatedAsyncioTestCase):
    make_plugin = fixtures.InviteFlowTests.make_plugin
    make_mute_plugin = fixtures.InviteFlowTests.make_mute_plugin
    mute_raw = staticmethod(fixtures.InviteFlowTests.mute_raw)

    def invite(self, bot, *, group=30000, platform='test'):
        event = fixtures.FakeEvent(
            dict(
                post_type='request',
                request_type='group',
                sub_type='invite',
                user_id=20000,
                self_id=10000,
                group_id=group,
                flag='same-local-id',
            ),
            bot,
        )
        event.get_platform_id = lambda: platform
        return event

    def notice(self, bot, at, *, join=False):
        return fixtures.FakeEvent(
            dict(
                post_type='notice',
                notice_type='group_increase' if join else 'group_decrease',
                sub_type='invite' if join else 'kick_me',
                group_id=30000,
                user_id=10000,
                self_id=10000,
                operator_id=40000,
                time=at,
            ),
            bot,
        )

    def setup_bans(self, entries):
        p = self.make_plugin()
        config = Config(ban_list=entries)
        p._get_ban_config = lambda: (config, '')
        p._record_profile_management = AsyncMock(return_value=True)
        return p, config

    async def test_existing_external_ban_retains_ownership(self):
        old = {
            'user_id': '20000',
            'duration': -1,
            'source': 'other',
            'reason': 'existing',
        }
        p, config = self.setup_bans([old])
        await p._ban_inviter('20000')
        self.assertEqual(config['ban_list'], [old])
        self.assertFalse(p._same_reviewed_ban('20000', config['ban_list'][0]))

    async def test_stale_kick_does_not_punish_new_membership(self):
        p = self.make_plugin()
        p.config['kick_revenge'] = {'kick_ban_operator': True, 'revenge_notify': False}
        bot = fixtures.ApiOnly()
        now = int(time.time())
        await p.on_group_join(self.notice(bot, now, join=True))
        await p.on_group_kick(self.notice(bot, now - 10))
        self.assertFalse(bot.calls)

    async def test_repeated_kick_does_not_punish_twice(self):
        p = self.make_plugin()
        p.config['kick_revenge'] = {'kick_ban_operator': True, 'revenge_notify': False}
        bot = fixtures.ApiOnly()
        ev = self.notice(bot, int(time.time()))
        await p.on_group_kick(ev)
        await p.on_group_kick(ev)
        self.assertEqual([name for name, _ in bot.calls].count('delete_friend'), 1)

    async def test_invite_disabling_during_review_stops_approval(self):
        p = self.make_plugin()

        async def review(*args, **kwargs):
            p.config['basic']['enable'] = False
            return {'action': 'approve'}

        p._ask_llm = review
        bot = fixtures.FakeBot()
        await p.on_group_invite(self.invite(bot))
        self.assertNotIn('set_group_add_request', [name for name, _ in bot.calls])

    async def test_mute_disabling_during_review_stops_retaliation(self):
        p = self.make_mute_plugin()
        p.config['risk_control']['mute_scene_review'] = True

        async def review(*args):
            p.config['basic']['enable'] = False
            return dict(unknown(), action='leave')

        p._ask_mute_scene = review
        bot = fixtures.FakeBot()
        await p.on_group_mute(
            fixtures.FakeEvent(
                self.mute_raw(time=int(time.time()), duration=86400), bot
            )
        )
        self.assertFalse(bot.calls)

    async def test_admission_not_reused_for_new_join(self):
        p = self.make_plugin()
        now = int(time.time())
        p._kv['invite_records'] = {
            '30000': [
                dict(
                    record_id='row',
                    request_key='req',
                    time=now,
                    inviter='20000',
                    self_id='10000',
                    platform_id='test',
                    target_state='VERIFIED',
                    execution_state='APPROVED',
                )
            ]
        }
        p.config['kick_revenge'] = {'record_group_join': False, 'revenge_notify': False}
        bot = fixtures.FakeBot()
        await p.on_group_join(self.notice(bot, now, join=True))
        await p.on_group_kick(self.notice(bot, now + 1))
        await p.on_group_join(self.notice(bot, now + 2, join=True))
        relation = next(iter(p._kv[RELATIONS_KEY]['records'].values()))
        self.assertEqual(relation['inviter'], '')

    async def test_explicitly_verified_approval_can_bind(self):
        p = self.make_plugin()
        now = int(time.time())
        p._kv['invite_records'] = {
            '30000': [
                dict(
                    record_id='row',
                    request_key='req',
                    time=now,
                    inviter='20000',
                    self_id='10000',
                    platform_id='test',
                    target_state='VERIFIED',
                    execution_state='ALREADY_APPROVED_VERIFIED',
                )
            ]
        }
        await p.on_group_join(self.notice(fixtures.FakeBot(), now, join=True))
        self.assertEqual(
            next(iter(p._kv[RELATIONS_KEY]['records'].values()))['inviter'], '20000'
        )

    async def test_pre_action_mute_storage_failure_can_retry(self):
        p = self.make_mute_plugin()
        p.config['risk_control']['mute_scene_review'] = True
        p._ask_mute_scene = AsyncMock(return_value=unknown())
        get = p.get_kv_data
        fault = True

        async def read(key, default):
            if key == 'mute_counts_scoped_v1' and fault:
                raise OSError('temporary failure')
            return await get(key, default)

        p.get_kv_data = read
        ev = fixtures.FakeEvent(
            self.mute_raw(time=int(time.time())), fixtures.FakeBot()
        )
        await p.on_group_mute(ev)
        fault = False
        await p.on_group_mute(ev)
        self.assertEqual(list(p._kv.get('mute_counts_scoped_v1', {}).values()), [1])

    async def test_invite_ids_are_independent_between_platforms(self):
        p = self.make_plugin(membership=['OUT'] * 6)
        bot_a, bot_b = fixtures.FakeBot(), fixtures.FakeBot()
        await p.on_group_invite(self.invite(bot_a))
        await p.on_group_invite(self.invite(bot_b, platform='other'))
        self.assertIn('set_group_add_request', [name for name, _ in bot_b.calls])
        self.assertEqual(len(p._kv['invite_records']['30000']), 2)

    async def test_direct_mute_uses_original_platform_for_same_account(self):
        p = self.make_mute_plugin(
            mute_retaliation_enable=False,
            profile_mute_enable=False,
            profile_mute_direct_blacklist=True,
            mute_ban_mode='delete_friend',
        )
        del p._apply_mute_ban
        bot_a, bot_b = fixtures.ApiOnly(), fixtures.ApiOnly()
        raw = self.mute_raw(time=int(time.time()))
        a, b = fixtures.FakeEvent(raw, bot_a), fixtures.FakeEvent(raw, bot_b)
        b.get_platform_id = lambda: 'other'
        run = p._run_direct_job
        p._run_direct_job = AsyncMock(return_value=set())
        await p.on_group_mute(a)
        await p.on_group_mute(b)
        p._run_direct_job = run
        key = next(
            k
            for k, job in p._kv['mute_event_jobs'].items()
            if job['payload']['platform_id'] == 'test'
        )
        await p._run_direct_job(key)
        self.assertIn('delete_friend', [name for name, _ in bot_a.calls])
        self.assertNotIn('delete_friend', [name for name, _ in bot_b.calls])

    async def test_invalid_blacklist_is_not_confirmed_clear(self):
        p, _ = self.setup_bans({'invalid': True})
        await p._unban_text('20000', '误封')
        p._record_profile_management.assert_not_awaited()

    async def test_legacy_identity_is_removed_on_unban(self):
        p, config = self.setup_bans([{'qq': '20000', 'duration': -1}])
        await p._unban_text('20000')
        self.assertEqual(config['ban_list'], [])

    async def test_existing_external_ban_survives_alias_migration(self):
        guard = {'user_id': '20000', 'ban_id': 'guard', 'source': 'group_invite_guard'}
        external = {'qq': '20000', 'source': 'other'}
        p, config = self.setup_bans([guard, external])
        p._migrate_ban_list_sync()
        self.assertEqual(
            [item['source'] for item in config['ban_list']],
            ['group_invite_guard', 'other'],
        )
        self.assertFalse(p._same_reviewed_ban('20000', guard))

    async def test_invite_uses_verified_login_scope_when_self_id_is_absent(self):
        p = self.make_plugin(membership=['OUT'] * 6)
        bot_a, bot_b = fixtures.ApiOnly(10000), fixtures.ApiOnly(10001)
        for bot in (bot_a, bot_b):
            event = self.invite(bot)
            event.message_obj.raw_message.pop('self_id')
            await p.on_group_invite(event)
        self.assertIn('set_group_add_request', [name for name, _ in bot_b.calls])
        self.assertEqual(
            {row['self_id'] for row in p._kv['invite_records']['30000']},
            {'10000', '10001'},
        )

    async def test_approval_switch_is_rechecked_before_protocol_fallback(self):
        p = self.make_plugin()

        class Bot(fixtures.ApiOnly):
            async def set_group_add_request(self, **kwargs):
                p.config['decision']['auto_approve'] = False
                raise NotImplementedError('not implemented')

        bot = Bot()
        await p.on_group_invite(self.invite(bot))
        self.assertNotIn('set_group_add_request', [name for name, _ in bot.calls])

    async def test_unsubmitted_approval_does_not_claim_a_join(self):
        p = self.make_plugin()
        now = int(time.time())
        p._kv['invite_records'] = {
            '30000': [
                dict(
                    record_id='row',
                    request_key='req',
                    time=now,
                    inviter='20000',
                    self_id='10000',
                    platform_id='test',
                    target_state='VERIFIED',
                    execution_state='APPROVE_IN_FLIGHT',
                )
            ]
        }
        await p.on_group_join(self.notice(fixtures.FakeBot(), now, join=True))
        self.assertEqual(
            next(iter(p._kv[RELATIONS_KEY]['records'].values()))['inviter'], ''
        )

    async def test_distinct_expired_external_entry_does_not_prevent_new_guard_ban(self):
        p, config = self.setup_bans(
            [{'uin': '20000', 'source': 'other', 'duration': 10, 'ban_time': 1}]
        )
        await p._ban_inviter('20000')
        self.assertEqual(config['ban_list'][0]['source'], 'group_invite_guard')

    async def test_disabled_guard_pauses_pending_profile_delivery(self):
        p = self.make_mute_plugin(
            mute_retaliation_enable=False, profile_mute_enable=True
        )
        raw = self.mute_raw(time=int(time.time()))
        await p._prepare_personal_mute_job(
            fixtures.FakeEvent(raw, fixtures.FakeBot()),
            raw,
            '30000',
            '20000',
            True,
            False,
        )
        import types

        recorder = AsyncMock(return_value={'status': 'recorded'})
        p._get_profile_plugin_instance = lambda: types.SimpleNamespace(
            record_bot_mute_event=recorder
        )
        p.config['basic']['enable'] = False
        await p._recover_mute_jobs()
        recorder.assert_not_awaited()

    async def test_disabling_operator_retaliation_during_notice_stops_punishment(self):
        p = self.make_plugin()
        p.config['kick_revenge'] = {
            'kick_ban_operator': True,
            'revenge_notify': False,
            'ban_notice_message': 'notice',
        }

        class Bot(fixtures.ApiOnly):
            async def send_private_msg(self, **kwargs):
                p.config['kick_revenge']['kick_ban_operator'] = False

        bot = Bot()
        await p.on_group_kick(self.notice(bot, int(time.time())))
        self.assertNotIn('delete_friend', [name for name, _ in bot.calls])

    async def test_scoped_legacy_pending_invite_can_resume_and_bind(self):
        p = self.make_plugin(membership=['OUT', 'OUT', 'IN'])
        event = self.invite(fixtures.FakeBot())
        raw = event.message_obj.raw_message
        legacy_key = p._make_request_key(raw, raw['flag'])
        p._kv['invite_records'] = {
            '30000': [
                dict(
                    record_id='row',
                    request_key=legacy_key,
                    time=int(time.time()),
                    inviter='20000',
                    self_id='10000',
                    platform_id='test',
                    target_state='VERIFIED',
                    execution_state='RECEIVED',
                )
            ]
        }
        await p.on_group_invite(event)
        self.assertEqual(len(p._kv['invite_records']['30000']), 1)
        self.assertEqual(
            next(iter(p._kv[RELATIONS_KEY]['records'].values()))['inviter'], '20000'
        )

    async def test_invite_query_preserves_current_join_notice_attribution(self):
        p = self.make_plugin(membership=['OUT', 'IN'])
        now = int(time.time())
        p._kv['invite_records'] = {
            '30000': [
                dict(
                    record_id='prior',
                    request_key='prior',
                    time=now,
                    inviter='40000',
                    self_id='10000',
                    platform_id='test',
                    target_state='VERIFIED',
                    execution_state='APPROVED',
                )
            ]
        }
        bot = fixtures.FakeBot()

        async def review(*args, **kwargs):
            await p.on_group_join(self.notice(bot, now, join=True))
            return {'action': 'approve'}

        p._ask_llm = review
        await p.on_group_invite(self.invite(bot))
        relation = next(iter(p._kv[RELATIONS_KEY]['records'].values()))
        self.assertEqual(relation['inviter'], '40000')
        self.assertEqual(relation['request_key'], 'prior')
        self.assertEqual(relation['operator'], '40000')
        self.assertTrue(relation['event_key'].startswith('relation:notice:'))

    async def test_early_notice_proof_is_required_to_fill_existing_unknown_inviter(
        self,
    ):
        import inspect

        p = self.make_plugin()
        recorder = p.record_bot_group_relation
        self.assertIn('early_join_notice_key', inspect.signature(recorder).parameters)
        now = int(time.time())
        await p.on_group_join(self.notice(fixtures.FakeBot(), now, join=True))
        relation = next(iter(p._kv[RELATIONS_KEY]['records'].values()))
        relation.update(early_invite_claim='match', invite_join_notice=True)
        notice_key = relation['event_key']
        params = dict(
            platform_id='test',
            self_id='10000',
            group_id='30000',
            membership='IN',
            evidence='query',
            inviter='40000',
            request_key='match',
            expected_revision=relation['revision'],
        )
        await recorder(
            **params,
            event_key='relation:query:unmatched',
            early_join_notice_key='wrong',
        )
        self.assertEqual(
            next(iter(p._kv[RELATIONS_KEY]['records'].values()))['inviter'], ''
        )
        await recorder(
            **params, event_key='relation:query:match', early_join_notice_key=notice_key
        )
        relation = next(iter(p._kv[RELATIONS_KEY]['records'].values()))
        self.assertEqual(
            (relation['inviter'], relation['request_key'], relation['operator']),
            ('40000', 'match', '40000'),
        )
        await recorder(
            **dict(params, inviter='50000', expected_revision=relation['revision']),
            event_key='trusted:manual',
        )
        self.assertEqual(
            next(iter(p._kv[RELATIONS_KEY]['records'].values()))['inviter'], '50000'
        )

    async def test_private_invite_rechecks_guard_and_sender_after_model(self):
        from test_appeals import AppealEvent

        for change in ('disable', 'sender'):
            with self.subTest(change=change):
                p = self.make_plugin()
                event = AppealEvent('邀请你加群')

                async def decide(*args):
                    if change == 'disable':
                        p.config['basic']['enable'] = False
                    else:
                        event.sender = '22000'
                    return {'is_invite_intent': True, 'reply': '好'}

                p._ask_private_intent = decide
                await p.on_private_invite_intent(event)
                self.assertFalse(event.stopped)
                self.assertFalse(event.sent)

    async def test_inquiry_rechecks_switch_and_group_wake_after_model(self):
        from test_appeals import AppealEvent

        for change in ('disable', 'wake'):
            with self.subTest(change=change):
                p = self.make_plugin()
                event = AppealEvent('为什么拉黑我', group='30000')

                async def decide(*args):
                    if change == 'disable':
                        p.config['private_intent'] = {'enable_blacklist_inquiry': False}
                    else:
                        event.is_at_or_wake_command = False
                    return {
                        'is_guard_related': True,
                        'is_inquiry': True,
                        'reply': '原因',
                    }

                p._ask_blacklist_inquiry = decide
                await p.on_private_blacklist_inquiry(event)
                self.assertFalse(event.stopped)
                self.assertFalse(event.sent)

    async def test_auto_appeal_pauses_before_writes_when_locks_are_waited(self):
        import asyncio

        for lock_name in ('_mute_action_lock', '_mute_delivery_lock', '_qq_tools_lock'):
            with self.subTest(lock=lock_name):
                entry = {
                    'user_id': '20000',
                    'source': 'group_invite_guard',
                    'ban_id': 'fixture',
                    'duration': -1,
                }
                p, config = self.setup_bans([entry])
                lock = p._invite_lock(lock_name)
                await lock.acquire()
                task = asyncio.create_task(p._unban_text('20000', reviewed_ban=entry, review_authorized=lambda: True))
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                p.config['basic']['enable'] = False
                lock.release()
                self.assertIs(await task, False)
                self.assertEqual(config['ban_list'], [entry])
                self.assertFalse(p.put_calls)
                await p._unban_text('20000')
                self.assertFalse(config['ban_list'])

    async def test_join_notice_waiting_for_approval_uses_confirmed_current_request(
        self,
    ):
        for old in (False, True):
            with self.subTest(old=old):
                await self._approval_notice_round(old=old, expected="20000")

    async def test_unreliable_join_notice_does_not_bind_pending_or_old_request(self):
        for updates, reject in (
            ({"operator_id": 40000}, False),
            ({"time": 0}, False),
            ({"sub_type": "approve"}, False),
            ({"post_type": "message"}, False),
            ({"time": "invalid"}, False),
            ({}, True),
        ):
            with self.subTest(updates=updates, reject=reject):
                await self._approval_notice_round(
                    old=True, updates=updates, reject=reject
                )

    async def _approval_notice_round(
        self, *, old, updates=None, reject=False, expected=""
    ):
        def invite(flag, sender):
            event = self.invite(bot)
            event.message_obj.raw_message.update(flag=flag, user_id=sender)
            return event

        p = self.make_plugin(
            membership=["OUT"] * 5 + ["IN"] if old else ["OUT", "OUT", "IN"]
        )
        observed = []
        make_notice = self.notice

        class Bot(fixtures.FakeBot):
            async def set_group_add_request(self, **params):
                await super().set_group_add_request(**params)
                if params["flag"] != "current":
                    return
                notice = make_notice(self, int(time.time()), join=True)
                notice.message_obj.raw_message["operator_id"] = 20000
                notice.message_obj.raw_message.update(updates or {})
                await p.on_group_join(notice)
                relation = next(iter(p._kv[RELATIONS_KEY]["records"].values()))
                observed.append((relation["membership"], relation["inviter"]))
                if reject:
                    raise RuntimeError("approval failed")

        bot = Bot()
        if old:
            await p.on_group_invite(invite("old", 40000))
        await p.on_group_invite(invite("current", 20000))
        relation = next(iter(p._kv[RELATIONS_KEY]["records"].values()))
        self.assertEqual(observed, [("IN", "")])
        self.assertEqual(relation["inviter"], expected)
        current = p._kv["invite_records"]["30000"][-1]
        self.assertEqual(
            current["execution_state"], "ACTION_FAILED" if reject else "APPROVED"
        )
        if expected:
            self.assertEqual(relation["request_key"], current["request_key"])

    async def test_automatic_appeal_rechecks_full_authority_before_unlock(self):
        import asyncio
        from test_appeals import AppealEvent

        for change in ("self_review", "tool", "admin", "sender"):
            with self.subTest(change=change):
                entry = {
                    "user_id": "20000",
                    "source": "group_invite_guard",
                    "ban_id": "fixture",
                    "duration": -1,
                }
                p, config = self.setup_bans([entry])
                p._ask_blacklist_inquiry = AsyncMock(
                    return_value={
                        "is_guard_related": True,
                        "is_appeal": True,
                        "wants_human": False,
                    }
                )
                p._review_own_appeal = AsyncMock(return_value=("restore", "恢复"))
                event = AppealEvent("我要申诉", sender="20000")
                lock = p._invite_lock("_qq_tools_lock")
                await lock.acquire()
                entering = asyncio.Event()
                unban = p._unban_text

                async def unban_when_waiting(*args, **kwargs):
                    entering.set()
                    return await unban(*args, **kwargs)

                p._unban_text = unban_when_waiting
                task = asyncio.create_task(p.on_private_blacklist_inquiry(event))
                try:
                    await asyncio.wait_for(entering.wait(), 1)
                    if change == "self_review":
                        p.config["private_intent"] = {"self_appeal_review": False}
                    elif change == "tool":
                        p.config["llm_integration"] = {"llm_tool_ban": False}
                    elif change == "admin":
                        p.config["llm_integration"] = {"llm_tool_require_admin": True}
                        event.is_admin = lambda: False
                    else:
                        event.sender = "21000"
                finally:
                    lock.release()
                await asyncio.wait_for(task, 1)
                self.assertEqual(config["ban_list"], [entry])
                self.assertNotIn("direct_unban_watermarks", p._kv)
                self.assertNotIn("mute_event_jobs", p._kv)
                p._record_profile_management.assert_not_awaited()
                await unban("20000")
                self.assertFalse(config["ban_list"])

    async def test_restart_with_unknown_approval_outcome_does_not_assign_an_old_inviter(
        self,
    ):
        import asyncio

        p = self.make_plugin(membership=["OUT"] * 5)

        class Bot(fixtures.FakeBot):
            async def set_group_add_request(self, **params):
                if params["flag"] == "interrupted":
                    raise asyncio.CancelledError
                await super().set_group_add_request(**params)

        bot = Bot()
        old = self.invite(bot)
        old.message_obj.raw_message.update(flag="old", user_id=40000)
        await p.on_group_invite(old)
        pending = self.invite(bot)
        pending.message_obj.raw_message["flag"] = "interrupted"
        with self.assertRaises(asyncio.CancelledError):
            await p.on_group_invite(pending)
        restarted = self.make_plugin()
        restarted._kv = p._kv
        await restarted.on_group_join(self.notice(bot, int(time.time()), join=True))
        relation = next(iter(restarted._kv[RELATIONS_KEY]["records"].values()))
        self.assertEqual((relation["membership"], relation["inviter"]), ("IN", ""))
