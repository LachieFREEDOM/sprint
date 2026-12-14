import json, os, sys, tempfile, unittest
from datetime import datetime, timedelta
from unittest import mock
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ['SPRINT_PROFILE'] = os.path.join(ROOT, 'tests', 'profile.json')
os.environ.pop('SPRINT_SB_ROOT', None)
import sprint as N

MEL = N.MEL
NOW = datetime(2026, 12, 14, 22, 0, tzinfo=MEL)


def grok(pct=40.0, reset_h=60.0, age_h=0.5):
    return dict(status='ok', pct_used=pct, resets_at=NOW + timedelta(hours=reset_h), observed_at=NOW - timedelta(hours=age_h), source='t')


def codex(used=10.0, reset_h=100.0, reached=None):
    return dict(status='ok', windows=[dict(name='primary', used_pct=used, window_h=168, resets_at=NOW + timedelta(hours=reset_h))],
                plan='pro', observed_at=NOW - timedelta(hours=1), source='t', limit_reached=reached, paid_credits_present=True)


def sb(worker=True, cooldowns=None, claude_used=5):
    return dict(status='ok', worker_up=worker, cooldowns=cooldowns or {}, active_jobs={},
                backend_concurrency={'codex': 2, 'claude': 2, 'grok': 2, 'cursor_cloud': 1, 'venice': 1},
                windows={'claude': dict(state='ok', used_today=claude_used, daily_cap=40), 'studio_claude': {}})


def venice(used=9000.0, cash=0.0, key=0.1):
    return dict(status='ok', observed_at=NOW, plan_credits_per_month=22500.0, used_month=used, remaining=22500 - used,
                used_day=100.0, month_start='2026-12-01', cash_day_spend=cash, level='ok', max_key_cap_pct=key, hot_key='k', source='t')


def src(**kw):
    base = dict(grok=grok(), codex=codex(), sb=sb(), venice=venice(),
                free=dict(status='ok', generated_at=NOW - timedelta(hours=2)), bypass=dict(status='ok', active=False), disk_pct=50.0)
    base.update(kw)
    return base


class Window(unittest.TestCase):
    def test_hours_minutes_overnight_open(self):
        self.assertEqual(N.parse_window('6h', NOW)[0], NOW + timedelta(hours=6))
        self.assertEqual(N.parse_window('90m', NOW)[0], NOW + timedelta(minutes=90))
        self.assertEqual(N.parse_window('6 hours', NOW)[0], NOW + timedelta(hours=6))
        end, _ = N.parse_window('overnight', NOW)
        self.assertEqual((end.day, end.hour), (15, 7))
        self.assertIsNone(N.parse_window(None, NOW)[0])
        self.assertIsNone(N.parse_window('until return', NOW)[0])
        self.assertEqual(N.parse_window('until-07:30', NOW)[0].hour, 7)

    def test_garbage_and_bounds_refused(self):
        for bad in ('banana', '0h', '8d', '-3h'):
            with self.assertRaises(ValueError):
                N.parse_window(bad, NOW)


class Grok(unittest.TestCase):
    def test_reset_inside_window_reports_expiring(self):
        p = N.plan_grok(grok(pct=50, reset_h=1), NOW, NOW + timedelta(hours=8))
        self.assertTrue(p['reset_inside_window'])
        self.assertGreater(p['expiring_pts'], 30)
        self.assertEqual(p['cap_pct'], 98.0)

    def test_reset_after_window_keeps_interactive_reserve(self):
        p = N.plan_grok(grok(pct=40, reset_h=60), NOW, NOW + timedelta(hours=8))
        self.assertFalse(p['reset_inside_window'])
        self.assertLessEqual(p['budget_pts'], 55 - p['interactive_reserve_pts'] + 0.01)
        self.assertGreater(p['budget_pts'], 0)

    def test_at_cap_not_usable(self):
        p = N.plan_grok(grok(pct=96, reset_h=60), NOW, NOW + timedelta(hours=8))
        self.assertFalse(p['usable'])
        self.assertEqual(p['grok_streams'], 0)

    def test_rolled_reading_is_not_trusted(self):
        p = N.plan_grok(grok(pct=90, reset_h=-2), NOW, NOW + timedelta(hours=6))
        self.assertIsNone(p['pct_used'])
        self.assertEqual(p['status'], 'stale')
        self.assertTrue(p['estimated'])

    def test_stale_reading_flagged(self):
        p = N.plan_grok(grok(age_h=5), NOW, NOW + timedelta(hours=6))
        self.assertEqual(p['status'], 'stale')


class Others(unittest.TestCase):
    def test_codex_limit_reached_unusable_and_warns_credits(self):
        p = N.plan_codex(codex(reached='primary'), NOW, NOW + timedelta(hours=6))
        self.assertFalse(p['usable'])
        self.assertIn('paid Codex credits', p['note'])
        self.assertFalse(N.plan_codex(codex(used=93), NOW, NOW + timedelta(hours=6))['usable'])

    def test_codex_login_expiry_inside_window_warns_and_past_expiry_blocks(self):
        c = dict(codex(), login_expires=NOW + timedelta(hours=3))
        p = N.plan_codex(c, NOW, NOW + timedelta(hours=8))
        self.assertIn('LOGIN EXPIRES', p['note'])
        self.assertTrue(p['usable'])
        c = dict(codex(), login_expires=NOW - timedelta(hours=1))
        self.assertFalse(N.plan_codex(c, NOW, NOW + timedelta(hours=8))['usable'])

    def test_claude_cooldown_stops_pool(self):
        s = sb(cooldowns={'studio_claude': dict(kind='quota', until='x')})
        self.assertFalse(N.plan_claude(s)['usable'])
        self.assertTrue(N.plan_claude(sb())['usable'])

    def test_venice_cash_or_hot_key_stops(self):
        self.assertFalse(N.plan_venice(venice(cash=0.5), NOW)['usable'])
        self.assertFalse(N.plan_venice(venice(key=0.85), NOW)['usable'])
        self.assertTrue(N.plan_venice(venice(), NOW)['usable'])

    def test_free_tier_public_only_and_stale(self):
        p = N.plan_free(dict(status='ok', generated_at=NOW - timedelta(hours=40)), NOW)
        self.assertFalse(p['usable'])
        self.assertIn('PUBLIC TEXT ONLY', N.plan_free(dict(status='ok', generated_at=NOW), NOW)['note'])


class Plan(unittest.TestCase):
    def test_subscriptions_before_grok_when_not_expiring(self):
        p = N.build_plan(src(), NOW, NOW + timedelta(hours=6), '6h')
        names = [x.split(' ')[0] for x in p['routing_order']]
        self.assertLess(names.index('codex'), names.index('grok'))
        self.assertLess(names.index('claude'), names.index('grok'))
        self.assertEqual(names[0], 'script')
        self.assertEqual(names[-1], 'free')

    def test_expiring_grok_goes_first(self):
        p = N.build_plan(src(grok=grok(pct=50, reset_h=1)), NOW, NOW + timedelta(hours=6), '6h')
        self.assertTrue(p['routing_order'][1].startswith('grok'))

    def test_exec_planning_only_until_a_run_is_active(self):
        p = N.build_plan(src(), NOW, NOW + timedelta(hours=6), '6h')
        self.assertIn('planning only', p['execution'])
        self.assertFalse(p['run_active'])
        q = N.build_plan(src(), NOW, NOW + timedelta(hours=6), '6h', run_active=True)
        self.assertIn('standing rule-1 Sprint exception', q['execution'])
        self.assertIn('rules 5, 24, 31 unchanged', q['execution'])
        self.assertTrue(q['run_active'])

    def test_declared_bypass_is_reported_separately(self):
        b = dict(status='ok', active=True, scope='s', expires=(NOW + timedelta(hours=1)).isoformat())
        p = N.build_plan(src(bypass=b), NOW, NOW + timedelta(hours=6), '6h')
        self.assertIn('separate declared bypass', p['execution'])

    def test_halt_on_disk_and_worker(self):
        p = N.build_plan(src(disk_pct=95.0, sb=sb(worker=False)), NOW, NOW + timedelta(hours=6), '6h')
        self.assertEqual(len(p['halt_now']), 2)

    def test_degraded_inputs_listed(self):
        p = N.build_plan(src(codex=dict(status='missing', source='x'), grok=grok(age_h=9)), NOW, NOW + timedelta(hours=6), '6h')
        joined = ' '.join(p['degraded_inputs'])
        self.assertIn('codex: missing', joined)
        self.assertIn('grok: stale', joined)
        self.assertNotIn('codex', p['usable_pools'])

    def test_open_ended_uses_horizon(self):
        p = N.build_plan(src(), NOW, None, 'open')
        self.assertIsNone(p['ends_at'])
        self.assertAlmostEqual(p['hours'], N.CFG['open_horizon_h'])


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.p = mock.patch.object(N, 'STATE', self.tmp)
        self.p.start()
        self.addCleanup(self.p.stop)

    def _gather(self, grok_status='ok'):
        s = src()
        if grok_status != 'ok':
            s['grok'] = dict(status=grok_status, source='x')
        return mock.patch.object(N, 'gather', return_value=s)

    def test_missing_required_grok_exits_2(self):
        with self._gather('missing'), mock.patch('sys.stderr'), mock.patch('sys.stdout'):
            self.assertEqual(N.main(['plan', '6h']), 2)

    def test_start_requires_words_then_status_then_stop(self):
        with self._gather(), mock.patch.object(N, 'now_mel', return_value=NOW), mock.patch('sys.stdout'), mock.patch('sys.stderr'):
            self.assertEqual(N.main(['start', '6h']), 2)
            self.assertEqual(N.main(['start', '6h', '--words', 'sprint 6h']), 0)
            self.assertEqual(N.main(['start', '2h', '--words', 'again']), 1)   # one run at a time
            self.assertEqual(N.main(['status']), 0)
            self.assertEqual(N.main(['stop', '--reason', 'returned']), 0)
            self.assertEqual(N.main(['status']), 1)
        hist = open(os.path.join(self.tmp, 'sprint', 'history.jsonl')).read().splitlines()
        self.assertEqual([json.loads(h)['event'] for h in hist], ['start', 'stop'])

    def test_bad_window_exits_2(self):
        with mock.patch('sys.stderr'):
            self.assertEqual(N.main(['plan', 'banana']), 2)


RC, MATRIX = N.load_recommend()


def active_plan(s=None, hours=6, run_active=True):
    return N.build_plan(s or src(), NOW, NOW + timedelta(hours=hours), f'{hours}h', run_active=run_active)


def job(**kw):
    base = dict(id='j', title='tidy the lessons audit helper', kind='research', task='research', est_minutes=10, steps=1, value=3)
    base.update(kw)
    return base


class Route(unittest.TestCase):
    def test_specialist_lane_gets_handoff_and_nothing_inline(self):
        r = N.route_job(job(lane='Keep'), active_plan(), RC, MATRIX)
        self.assertEqual(r['route'], 'handoff')
        self.assertEqual([o['route'] for o in r['eligible']], ['handoff'])
        self.assertNotIn('model', r)

    def test_long_or_multistep_job_goes_to_switchboard_even_when_grok_expires(self):
        s = src(grok=grok(pct=40, reset_h=1))
        for kw in (dict(est_minutes=45), dict(steps=5), dict(survive_turn=True)):
            r = N.route_job(job(**kw), active_plan(s), RC, MATRIX)
            self.assertEqual(r['route'], 'switchboard', kw)
            self.assertNotIn('inline', [o['route'] for o in r['eligible']])
            self.assertIn('survive the turn ending', r['reason'])

    def test_short_job_runs_inline_when_grok_headroom_expires_inside_the_run(self):
        s = src(grok=grok(pct=40, reset_h=1))
        r = N.route_job(job(), active_plan(s), RC, MATRIX)
        self.assertEqual(r['route'], 'inline')
        self.assertIn('standing', r['reason'])
        self.assertIn('inline', [o['route'] for o in r['eligible']])
        self.assertEqual(r['verifier']['family'] != 'xai', True)

    def test_short_job_prefers_subscription_when_grok_is_not_expiring(self):
        r = N.route_job(job(), active_plan(src(grok=grok(pct=40, reset_h=60))), RC, MATRIX)
        self.assertEqual(r['route'], 'switchboard')
        self.assertNotEqual(r['model']['family'], 'xai')
        self.assertIn('sb submit', r['sb_command'])

    def test_no_run_no_inline(self):
        s = src(grok=grok(pct=40, reset_h=1))
        r = N.route_job(job(), active_plan(s, run_active=False), RC, MATRIX)
        self.assertEqual(r['route'], 'switchboard')
        self.assertNotIn('inline', [o['route'] for o in r['eligible']])

    def test_no_headroom_anywhere_defers(self):
        s = src(grok=grok(pct=99, reset_h=60), codex=codex(used=99), venice=venice(cash=1.0),
                sb=sb(cooldowns={'claude': dict(kind='quota', until='x')}))
        r = N.route_job(job(), active_plan(s), RC, MATRIX)
        self.assertEqual(r['route'], 'defer')
        self.assertEqual(r['eligible'], [])

    def test_hard_limits_cannot_be_routed_or_overridden(self):
        for kw in (dict(title='send the weekly email to Alex'), dict(actions=['push']), dict(title='draft courtcase notice'),
                   dict(title='tidy medic health export'), dict(reversibility='irreversible'), dict(title='delete old logs'),
                   dict(title='rotate credential for X')):
            p = active_plan(src(grok=grok(pct=40, reset_h=1)))
            r = N.route_job(job(**kw), p, RC, MATRIX)
            self.assertEqual(r['route'], 'decision_queue', kw)
            self.assertEqual(r['eligible'], [])
            ok, msg = N.choose(job(**kw), p, RC, MATRIX, 'inline', 'grok', None, 'because')
            self.assertFalse(ok)
            self.assertIn('refused', msg)

    def test_shortlist_ranks_by_value_and_separates_non_runnable(self):
        p = active_plan(src(grok=grok(pct=40, reset_h=60)))
        sl = N.shortlist([job(id='lo', value=1), job(id='hi', value=5), job(id='lane', lane='keys'),
                          job(id='bad', title='send the digest')], p, RC, MATRIX)
        self.assertEqual([r['id'] for r in sl['runnable']], ['hi', 'lo'])
        self.assertEqual([r['id'] for r in sl['handoffs']], ['lane'])
        self.assertEqual([r['id'] for r in sl['decision_queue']], ['bad'])

    def test_choose_inside_set_logs_and_outside_is_refused(self):
        tmp = tempfile.mkdtemp()
        p = active_plan(src(grok=grok(pct=40, reset_h=60)))
        with mock.patch.object(N, 'STATE', tmp):
            ok, msg = N.choose(job(), p, RC, MATRIX, 'switchboard', 'codex', 'gpt-6.2-sol', 'codex has the most headroom')
            self.assertTrue(ok, msg)
            ok, msg = N.choose(job(), p, RC, MATRIX, 'switchboard', 'groq', 'openai/gpt-oss-120b', 'cheap')
            self.assertFalse(ok)
            self.assertIn('outside the eligible set', msg)
            ok, msg = N.choose(job(), p, RC, MATRIX, 'inline', 'grok', None, '')
            self.assertFalse(ok)      # inline is inside the set (active, short) but differs from the default: needs a reason
            self.assertIn('needs a reason', msg)
            ok, msg = N.choose(job(), p, RC, MATRIX, 'inline', 'grok', None, 'tiny edit, cheaper to do it here')
            self.assertTrue(ok, msg)
            lines = [json.loads(x) for x in open(os.path.join(tmp, 'sprint', 'history.jsonl'))]
        self.assertEqual([x['override'] for x in lines], [False, True])
        self.assertEqual(lines[0]['reason'], 'codex has the most headroom')

    def test_override_of_the_default_needs_a_reason(self):
        p = active_plan(src(grok=grok(pct=40, reset_h=60)))
        default = N.eligible_routes(job(), p, RC, MATRIX)['default']
        other = next(o for o in N.eligible_routes(job(), p, RC, MATRIX)['options'] if o['route'] == 'switchboard')
        with mock.patch.object(N, 'STATE', tempfile.mkdtemp()):
            ok, msg = N.choose(job(), p, RC, MATRIX, 'switchboard', other['backend'], other['model'], '')
        self.assertEqual(default, 'switchboard')
        self.assertTrue(ok)       # same route as default: no reason needed


class Models(unittest.TestCase):
    def test_private_code_picks_a_strong_paid_coder_never_free(self):
        p = active_plan(src(grok=grok(pct=40, reset_h=60)))
        r = N.route_job(job(kind='file', task='code', est_minutes=30), p, RC, MATRIX)
        self.assertIn(r['model']['id'], ('claude_opus', 'codex_sol'))
        self.assertFalse(any(x['pick'].startswith('free_') for x in r['eligible']))

    def test_uncensored_research_goes_to_venice(self):
        r = N.route_job(job(privacy='uncensored', est_minutes=30), active_plan(), RC, MATRIX)
        self.assertEqual(r['model']['backend'], 'venice')
        self.assertTrue(all(x['backend'] == 'venice' for x in r['eligible']))

    def test_public_text_goes_to_free_tier(self):
        r = N.route_job(job(task='writing', privacy='public_text', est_minutes=30), active_plan(), RC, MATRIX)
        self.assertIn(r['model']['backend'], ('opencode', 'groq'))
        self.assertIn('free tier first', r['model']['reason'])

    def test_verifier_is_always_a_different_family(self):
        s = src(grok=grok(pct=40, reset_h=60))
        for kw in (dict(), dict(task='code', kind='coding', est_minutes=30), dict(privacy='uncensored', est_minutes=30),
                   dict(task='writing', privacy='public_text', est_minutes=30)):
            r = N.route_job(job(**kw), active_plan(s), RC, MATRIX)
            self.assertIsNotNone(r['verifier'], kw)
            self.assertNotEqual(r['verifier']['family'], r['model']['family'], kw)

    def test_pool_nearest_reset_is_preferred(self):
        soon = N.route_job(job(est_minutes=30), active_plan(src(grok=grok(pct=40, reset_h=1))), RC, MATRIX)
        far = N.route_job(job(est_minutes=30), active_plan(src(grok=grok(pct=40, reset_h=60))), RC, MATRIX)
        self.assertEqual(soon['model']['family'], 'xai')
        self.assertIn('resets inside the window', soon['model']['reason'])
        self.assertNotEqual(far['model']['family'], 'xai')

    def test_matrix_copy_in_docs_matches_switchboard(self):
        mine = os.path.join(ROOT, 'model_matrix.json')
        self.assertEqual(json.load(open(mine)), MATRIX)



# ---------- NPC-74: calibration ledger, use-it-or-lose-it nudge, safety tripwires ----------

def meta(jid, created, finished=None, label='tidy the lessons audit helper', submitter='sprint', backend='codex',
         sb_label='COMPLETE', kind='research', **kw):
    m = dict(id=jid, created=created.timestamp(), started=created.timestamp(), label=label, submitter=submitter, kind=kind,
             backend_used=backend, model=None, status='done' if finished else 'running')
    if finished:
        m.update(finished=finished.timestamp(), sb_status=dict(label=sb_label))
    m.update(kw)
    return m


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sbroot = tempfile.mkdtemp()
        for pt in (mock.patch.object(N, 'STATE', self.tmp), mock.patch.object(N, 'SB_ROOT', self.sbroot)):
            pt.start()
            self.addCleanup(pt.stop)
        os.makedirs(os.path.join(self.tmp, 'sprint'))

    def put_job(self, m):
        d = os.path.join(self.sbroot, 'jobs', datetime.fromtimestamp(m['created'], MEL).strftime('%Y%m%d-%H%M%S-') + m['id'])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'meta.json'), 'w') as f:
            json.dump(m, f)

    def hist(self, *events):
        for e in events:
            N._hist(e)

    def reading(self, at, **pools):
        N._append(N._sp('pool_readings.jsonl'), dict(at=at.isoformat(), pools=pools))

    def start_run(self, start=NOW - timedelta(hours=2), hours=6):
        run = dict(id='sp-test', started_at=start.isoformat(), ends_at=(start + timedelta(hours=hours)).isoformat(),
                   label=f'{hours}h', words='sprint 6h')
        with open(os.path.join(self.tmp, 'sprint', 'active.json'), 'w') as f:
            json.dump(run, f)
        self.hist(dict(event='start', **run))
        return run


class Calibration(Tmp):
    def test_collect_records_each_sprint_job_once_with_prediction_and_actuals(self):
        t0 = NOW - timedelta(hours=3)
        self.start_run(start=t0)
        pred = dict(pick='codex_sol', backend='codex', model='gpt-6.2-sol', pool='chatgpt', task='research', score=0.8, fit=4,
                    est_minutes=20, est_pool_cost=0.333)
        self.hist(dict(event='choose', at=(t0 + timedelta(minutes=5)).isoformat(), label='tidy the lessons audit helper',
                       predicted=pred))
        self.reading(t0, chatgpt=10.0)
        self.reading(t0 + timedelta(minutes=40), chatgpt=12.5)
        self.put_job(meta('a1', t0 + timedelta(minutes=10), t0 + timedelta(minutes=35)))
        self.put_job(meta('other-bot', t0 + timedelta(minutes=10), t0 + timedelta(minutes=20), submitter='ledger', label='assess'))
        self.put_job(meta('before', t0 - timedelta(hours=5), t0 - timedelta(hours=4)))
        self.put_job(meta('running', t0 + timedelta(minutes=50)))
        new = N.collect(NOW)
        self.assertEqual([r['sb_job'] for r in new], ['a1'])
        r = new[0]
        self.assertEqual(r['run'], 'sp-test')
        self.assertEqual(r['predicted']['pick'], 'codex_sol')
        self.assertEqual(r['actual']['sb_status'], 'COMPLETE')
        self.assertEqual(r['actual']['wall_min'], 25.0)
        self.assertEqual(r['actual']['pool'], 'chatgpt')
        self.assertEqual(r['actual']['pool_delta'], 2.5)
        self.assertEqual(N.collect(NOW), [])            # append-only, one row per job
        self.assertEqual(len(N._read_jsonl(N.ledger_path())[0]), 1)

    def test_verdict_rows_join_into_the_summary(self):
        t0 = NOW - timedelta(hours=3)
        self.start_run(start=t0)
        self.put_job(meta('a1', t0 + timedelta(minutes=1), t0 + timedelta(minutes=11)))
        self.put_job(meta('a2', t0 + timedelta(minutes=2), t0 + timedelta(minutes=12), sb_label='PARTIAL'))
        N.collect(NOW)
        N.record_verdict('a1', True, NOW)
        N.record_verdict('a2', True, NOW)
        N.record_verdict('a2', False, NOW, 'tests failed')      # latest verdict wins
        s = N.summarize(N._ledger_jobs(N._read_jsonl(N.ledger_path())[0]))
        self.assertEqual(len(s), 1)
        self.assertEqual((s[0]['backend'], s[0]['kind'], s[0]['n'], s[0]['complete']), ('codex', 'research', 2, 1))
        self.assertEqual((s[0]['verified_pass'], s[0]['verified_n']), (1, 1 + 1))
        self.assertEqual(s[0]['mean_wall_min'], 10.0)

    def test_suggestions_propose_but_never_edit_the_matrix(self):
        mpath = os.path.join(ROOT, 'model_matrix.json')
        before = open(mpath, 'rb').read()
        t0 = NOW - timedelta(hours=5)
        self.start_run(start=t0)
        for i in range(6):
            lab = f'job {i}'
            self.hist(dict(event='choose', at=(t0 + timedelta(minutes=i)).isoformat(), label=lab,
                           predicted=dict(pick='codex_sol', backend='codex', pool='chatgpt', task='code', fit=5, est_minutes=10)))
            self.put_job(meta(f'j{i}', t0 + timedelta(minutes=2 * i), t0 + timedelta(minutes=2 * i + 30), label=lab,
                              sb_label='COMPLETE' if i < 2 else 'FAILED'))
        doc = N.calibrate(NOW, MATRIX)
        self.assertFalse(doc['applied'])
        self.assertIn('SUGGESTION', doc['note'])
        fit = [g for g in doc['suggestions'] if g['field'] == 'fit.code']
        self.assertEqual((fit[0]['pick'], fit[0]['current'], fit[0]['proposed']), ('codex_sol', 5, 4))
        dur = [g for g in doc['suggestions'] if g['target'] == 'job estimates']
        self.assertEqual(dur[0]['proposed'], 3.0)            # 30 min jobs estimated at 10
        self.assertTrue(os.path.exists(os.path.join(self.tmp, 'sprint', 'calibration_suggestions.json')))
        self.assertEqual(open(mpath, 'rb').read(), before)
        self.assertIn('SUGGESTIONS (not applied)', N.calibrate_human(doc))

    def test_too_few_jobs_suggests_nothing(self):
        t0 = NOW - timedelta(hours=2)
        self.start_run(start=t0)
        self.put_job(meta('a1', t0 + timedelta(minutes=1), t0 + timedelta(minutes=11), sb_label='FAILED'))
        self.assertEqual(N.calibrate(NOW, MATRIX)['suggestions'], [])

    def test_choose_logs_the_prediction(self):
        p = active_plan(src(grok=grok(pct=40, reset_h=60)))
        ok, _ = N.choose(job(est_minutes=30), p, RC, MATRIX, 'switchboard', 'codex', 'gpt-6.2-sol', 'x')
        self.assertTrue(ok)
        e = N._read_jsonl(N._run_paths()[2])[0][-1]
        self.assertEqual(e['label'], 'tidy the lessons audit helper')
        self.assertEqual((e['predicted']['pick'], e['predicted']['pool'], e['predicted']['est_minutes']), ('codex_sol', 'chatgpt', 30))
        self.assertAlmostEqual(e['predicted']['est_pool_cost'], 0.5)

    def test_cli_calibrate_and_verdict(self):
        with mock.patch.object(N, 'now_mel', return_value=NOW), mock.patch('sys.stdout'), mock.patch('sys.stderr'):
            self.assertEqual(N.main(['calibrate']), 0)
            self.assertEqual(N.main(['verdict', '--sb-job', 'x']), 2)
            self.assertEqual(N.main(['verdict', '--sb-job', 'x', '--result', 'pass']), 0)
        self.assertEqual(N._read_jsonl(N.ledger_path())[0][-1]['type'], 'verdict')


def nplan(**kw):
    return N.build_plan(src(**kw), NOW, NOW + timedelta(hours=24), 'nudge')


class Nudge(Tmp):
    def test_thresholds(self):
        line, _ = N.nudge_check(nplan(grok=grok(pct=30, reset_h=10)), NOW, {})
        self.assertIn('grok 70% unused, resets in 10h', line)
        self.assertIn('nothing starts without your words', line)
        for g in (grok(pct=30, reset_h=30), grok(pct=70, reset_h=10)):      # reset too far / too little left
            self.assertEqual(N.nudge_check(nplan(grok=g), NOW, {})[0], '')
        cfg = dict(N.CFG, nudge=dict(N.CFG['nudge'], min_left_pct=80.0))
        self.assertEqual(N.nudge_check(nplan(grok=grok(pct=30, reset_h=10)), NOW, {}, cfg)[0], '')

    def test_codex_weekly_window_nudges_but_short_window_does_not(self):
        wk = codex(used=20, reset_h=12)
        self.assertIn('codex 80% unused', N.nudge_check(nplan(codex=wk), NOW, {})[0])
        short = codex(used=20, reset_h=3)
        short['windows'][0]['window_h'] = 5
        self.assertEqual(N.nudge_check(nplan(codex=short), NOW, {})[0], '')

    def test_venice_near_month_end(self):
        late = NOW.replace(day=31, hour=10)
        p = N.build_plan(src(), late, late + timedelta(hours=24), 'nudge')
        self.assertIn('venice 60% unused', N.nudge_check(p, late, {})[0])

    def test_one_nudge_per_pool_per_reset_and_silent_during_a_run(self):
        p = nplan(grok=grok(pct=30, reset_h=10))
        self.assertEqual(N.nudge_check(p, NOW, {}, run_active=True)[0], '')
        line = N.nudge(p, NOW)
        self.assertTrue(line)
        self.assertEqual(N.nudge(p, NOW + timedelta(minutes=30)), '')
        nxt = nplan(grok=grok(pct=30, reset_h=10 + 168))        # next week's reset window
        nxt['pools']['grok']['hours_to_reset'] = 10.0
        self.assertTrue(N.nudge(nxt, NOW))
        self.assertEqual([e['event'] for e in N._read_jsonl(N._run_paths()[2])[0]], ['nudge', 'nudge'])

    def test_peek_does_not_mark(self):
        p = nplan(grok=grok(pct=30, reset_h=10))
        self.assertTrue(N.nudge(p, NOW, mark=False))
        self.assertTrue(N.nudge(p, NOW))

    def test_cli_silent_when_nothing_qualifies(self):
        import io
        out = io.StringIO()
        with mock.patch.object(N, 'gather', return_value=src()), mock.patch.object(N, 'now_mel', return_value=NOW), \
                mock.patch('sys.stdout', out):
            self.assertEqual(N.main(['nudge']), 0)
        self.assertEqual(out.getvalue(), '')
        out = io.StringIO()
        with mock.patch.object(N, 'gather', return_value=src(grok=grok(pct=10, reset_h=5))), \
                mock.patch.object(N, 'now_mel', return_value=NOW), mock.patch('sys.stdout', out):
            self.assertEqual(N.main(['nudge']), 0)
        self.assertEqual(len(out.getvalue().strip().splitlines()), 1)


class Tripwires(Tmp):
    def guard(self, run, now=NOW, plan=None):
        self.alert = mock.Mock(return_value='delivered')
        return N.guard(run, now, plan, alert=self.alert)

    def assert_halted(self, res, needle):
        self.assertTrue(res['halted'], res)
        self.assertTrue(any(needle in r for r in res['reasons']), res['reasons'])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'sprint', 'active.json')))
        stop = N._read_jsonl(N._run_paths()[2])[0][-1]
        self.assertEqual((stop['event'], stop['tripwire']), ('stop', True))
        self.assertTrue(os.path.exists(res['file']))
        self.alert.assert_called_once()
        self.assertEqual(self.alert.call_args.kwargs['slug'], 'sprint-tripwire')

    def test_clear_run_is_not_halted(self):
        run = self.start_run()
        t0 = NOW - timedelta(hours=1)
        self.put_job(meta('ok1', t0, t0 + timedelta(minutes=10)))
        self.put_job(meta('bad1', t0, t0 + timedelta(minutes=20), sb_label='FAILED'))
        self.put_job(meta('other', t0, t0 + timedelta(minutes=30), submitter='ledger', sb_label=None))   # not ours
        res = self.guard(run)
        self.assertFalse(res['halted'], res)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, 'sprint', 'active.json')))

    def test_consecutive_non_complete_jobs_halt(self):
        run = self.start_run()
        t0 = NOW - timedelta(hours=1)
        self.put_job(meta('ok1', t0, t0 + timedelta(minutes=5)))
        for i, lab in enumerate(('FAILED', 'PARTIAL', 'BLOCKED')):
            self.put_job(meta(f'b{i}', t0, t0 + timedelta(minutes=10 + i), sb_label=lab))
        self.assert_halted(self.guard(run), '3 consecutive failed or non-complete jobs')

    def test_burn_rate_over_threshold_halts(self):
        run = self.start_run()
        self.reading(NOW - timedelta(hours=1), x=40.0)
        self.reading(NOW - timedelta(minutes=30), x=41.0)
        res = self.guard(run, plan=active_plan(src(grok=grok(pct=50.0))))     # 10 pts in 1h > 8/h
        self.assert_halted(res, 'x pool burning 10.0/h')

    def test_burn_rate_ignores_a_pool_reset(self):
        run = self.start_run()
        self.reading(NOW - timedelta(hours=1), x=90.0)
        self.reading(NOW - timedelta(minutes=30), x=1.0)
        self.assertFalse(self.guard(run, plan=active_plan(src(grok=grok(pct=2.0))))['halted'])

    def test_hard_limit_attempt_at_the_router_halts(self):
        run = self.start_run()
        self.hist(dict(event='hard_limit_attempt', at=NOW.isoformat(), label='send the digest', reason='hard limit: send'))
        self.assert_halted(self.guard(run), 'hard-limit action reached the router')

    def test_hard_limit_job_submitted_to_the_switchboard_halts(self):
        run = self.start_run()
        self.put_job(meta('p1', NOW - timedelta(minutes=10), label='push the your-ops-repo branch'))     # still running
        self.assert_halted(self.guard(run), 'hard-limit job submitted during the run')

    def test_noisy_label_words_and_cancels_do_not_halt(self):
        run = self.start_run()
        t0 = NOW - timedelta(minutes=50)
        self.put_job(meta('w1', t0, t0 + timedelta(minutes=5), label='[inline bypass] Wave 1: estate scan, health, routines'))
        self.put_job(meta('c1', t0, t0 + timedelta(minutes=6), sb_label=None, status='cancelled'))
        self.put_job(meta('ok', t0, t0 + timedelta(minutes=7)))
        self.assertFalse(self.guard(run)['halted'])

    def test_missing_sb_status_halts(self):
        run = self.start_run()
        self.put_job(meta('n1', NOW - timedelta(minutes=30), NOW - timedelta(minutes=5), sb_label=None))
        self.assert_halted(self.guard(run), 'without an SB-STATUS line')

    def test_window_exceeded_halts(self):
        run = self.start_run(start=NOW - timedelta(hours=7), hours=6)
        self.assert_halted(self.guard(run), 'exceeded its declared window')

    def test_alert_failure_is_loud_but_the_halt_stands(self):
        run = self.start_run(start=NOW - timedelta(hours=7), hours=6)
        with mock.patch('sys.stderr'):
            res = N.guard(run, NOW, alert=mock.Mock(side_effect=OSError('gate down')))
        self.assertTrue(res['halted'])
        self.assertIn('ALERT FAILED', res['alert'])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'sprint', 'active.json')))

    def test_cli_choose_of_a_hard_limit_job_halts_the_active_run(self):
        self.start_run()
        for f in ('sb', 'model_matrix.json'):      # the recommender lives in the (patched) switchboard root
            os.symlink(os.path.join(ROOT, f), os.path.join(self.sbroot, f))
        jf = os.path.join(self.tmp, 'job.json')
        with open(jf, 'w') as f:
            json.dump(job(title='send the weekly email to Alex'), f)
        with mock.patch.object(N, 'gather', return_value=src()), mock.patch.object(N, 'now_mel', return_value=NOW), \
                mock.patch('notify_stub.deliver', return_value='ok'), mock.patch('sys.stdout'), mock.patch('sys.stderr'):
            rc = N.main(['choose', '--job', jf, '--route', 'inline', '--reason', 'x'])
        self.assertEqual(rc, 4)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'sprint', 'active.json')))
        events = [e['event'] for e in N._read_jsonl(N._run_paths()[2])[0]]
        self.assertEqual(events[-2:], ['hard_limit_attempt', 'stop'])

    def test_cli_guard_exit_codes(self):
        with mock.patch.object(N, 'gather', return_value=src()), mock.patch.object(N, 'now_mel', return_value=NOW), \
                mock.patch('notify_stub.deliver', return_value='ok'), mock.patch('sys.stdout'), mock.patch('sys.stderr'):
            self.assertEqual(N.main(['guard']), 0)                 # no active run
            self.start_run()
            self.assertEqual(N.main(['guard']), 0)
            self.assertEqual(len(N._read_jsonl(N._sp('pool_readings.jsonl'))[0]), 1)
            self.put_job(meta('n1', NOW - timedelta(minutes=30), NOW - timedelta(minutes=5), sb_label=None))
            self.assertEqual(N.main(['guard']), 4)



# ---------- Proposals 4-6: preview, pause/resume/focus/skip, failure playbooks ----------
class Controls(Tmp):
    def test_pause_refuses_choose_and_resume_restores(self):
        N.set_control(NOW, paused=True)
        ok, msg = N.choose(job(), active_plan(), RC, MATRIX, N.route_job(job(), active_plan(), RC, MATRIX)['route'])
        self.assertFalse(ok)
        self.assertIn('paused', msg)
        N.set_control(NOW, paused=False)
        r = N.route_job(job(), active_plan(), RC, MATRIX)
        ok, msg = N.choose(job(), active_plan(), RC, MATRIX, r['route'],
                           (r.get('model') or {}).get('backend'), (r.get('model') or {}).get('model'))
        self.assertTrue(ok, msg)

    def test_broken_control_file_fails_closed_as_paused(self):
        with open(N.control_path(), 'w') as f:
            f.write('{not json')
        self.assertTrue(N.load_control()['paused'])
        ok, msg = N.choose(job(), active_plan(), RC, MATRIX, 'switchboard')
        self.assertFalse(ok)

    def test_skip_pool_removes_it_from_every_option(self):
        base = N.eligible_routes(job(), active_plan(), RC, MATRIX)
        used = {N._pool_name(p['pool']) for p in base['picks']}
        self.assertTrue(used)
        top = N._pool_name(base['picks'][0]['pool'])
        N.set_control(NOW, skip_pools=[top])
        e = N.eligible_routes(job(), active_plan(), RC, MATRIX)
        self.assertNotIn(top, {N._pool_name(p['pool']) for p in e['picks']})
        self.assertTrue(any('skipped' in n for n in e.get('notes', [])) or e['default'] == 'defer')

    def test_skip_never_unblocks_a_hard_limit(self):
        N.set_control(NOW, skip_pools=['x', 'chatgpt', 'claude', 'venice', 'free'])
        e = N.eligible_routes(job(title='send the weekly email to Alex'), active_plan(), RC, MATRIX)
        self.assertEqual((e['default'], e['options']), ('decision_queue', []))

    def test_focus_boosts_matching_jobs_only(self):
        jobs = [job(id='a', title='tidy docs', value=4), job(id='b', title='edgebot backtest fix', value=4)]
        before = {r['id']: r['rank_score'] for r in N.shortlist(jobs, active_plan(), RC, MATRIX)['runnable']}
        N.set_control(NOW, focus='edgebot')
        after = {r['id']: r['rank_score'] for r in N.shortlist(jobs, active_plan(), RC, MATRIX)['runnable']}
        self.assertEqual(after['a'], before['a'])
        self.assertAlmostEqual(after['b'], round(before['b'] * 1.5, 3), places=2)

    def test_cli_control_commands_round_trip(self):
        with mock.patch('sys.stdout'), mock.patch('sys.stderr'):
            self.assertEqual(N.main(['pause', '--reason', 'call']), 0)
            self.assertTrue(N.load_control()['paused'])
            self.assertEqual(N.main(['skip', 'codex']), 0)
            self.assertEqual(N.load_control()['skip_pools'], ['chatgpt'])
            self.assertEqual(N.main(['unskip', 'codex']), 0)
            self.assertEqual(N.load_control()['skip_pools'], [])
            self.assertEqual(N.main(['focus']), 2)
            self.assertEqual(N.main(['focus', 'edgebot']), 0)
            self.assertEqual(N.main(['focus', '--clear']), 0)
            self.assertIsNone(N.load_control()['focus'])
            self.assertEqual(N.main(['resume']), 0)
        self.assertFalse(N.load_control()['paused'])
        ev = [json.loads(l) for l in open(os.path.join(self.tmp, 'sprint', 'history.jsonl'))]
        self.assertEqual(sum(1 for e in ev if e['event'] == 'control'), 6)

    def test_playbook_maps_each_failure_class_to_one_fixed_recovery(self):
        cases = {'HTTP 429 rate limit reached': 'quota', 'login expired, 401': 'auth', 'stalled: no output for 20 min': 'stall',
                 'model refused: content policy': 'refusal', '3 tests failed': 'verify_fail', 'segfault in worker': 'unknown'}
        for text, cls in cases.items():
            pb = N.playbook(text)
            self.assertEqual(pb['cls'], cls, text)
            self.assertLessEqual(pb['max_retries'], 1)
        self.assertEqual(N.playbook('weird')['max_retries'], 0)
        self.assertEqual(N.playbook('token expired')['max_retries'], 0)

    def test_preview_launches_nothing_and_writes_nothing(self):
        jobs = [job(id='a', value=5), job(id='b', title='send invoices'), job(id='c', lane='keys')]
        sl = N.shortlist(jobs, active_plan(), RC, MATRIX)
        pv = N.preview(active_plan(), sl)
        self.assertTrue(pv['launches_nothing'])
        self.assertEqual(pv['counts']['decision_queue'], 1)
        self.assertEqual(pv['counts']['handoffs'], 1)
        self.assertLessEqual(len(pv['first_wave']), 5)
        self.assertIn('nothing launched', N.preview_human(pv))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'sprint', 'history.jsonl')))


