"""End-to-end dry run of a full simulated Sprint run through the CLI: plan, start, route, shortlist, choose, guard, stop."""
import json, os, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FullRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = dict(os.environ, SPRINT_STATE=self.tmp, SPRINT_PROFILE=os.path.join(ROOT, 'tests', 'profile.json'),
                        SPRINT_CODEX_GLOB=os.path.join(self.tmp, 'none', '*.jsonl'), PYTHONPATH=os.path.join(ROOT, 'tests'))
        self.env.pop('SPRINT_SB_ROOT', None)
        # A minimal installation: a shared-pool usage feed and a job-runner root with the bundled recommender.
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        json.dump(dict(pct_used=30, observed_at=now.isoformat(), resets_at=(now + timedelta(hours=40)).isoformat()),
                  open(os.path.join(self.tmp, 'grokbot_usage_feed.json'), 'w'))
        json.dump(dict(backend_concurrency=dict(codex=2, claude=2, grok=2)), open(os.path.join(self.tmp, 'policy.json'), 'w'))
        os.makedirs(os.path.join(self.tmp, 'state'))
        json.dump(dict(backends={}), open(os.path.join(self.tmp, 'state', 'backends.json'), 'w'))
        for f in ('sb', 'model_matrix.json'):
            os.symlink(os.path.join(ROOT, f), os.path.join(self.tmp, f))

    def cli(self, *args):
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'sprint.py'), *args], capture_output=True, text=True,
                           env=self.env, cwd=self.tmp, timeout=60)
        return r.returncode, r.stdout, r.stderr

    def job(self, name, **kw):
        d = dict(id=name, title='add tests for the parser', kind='coding', task='code', est_minutes=15, steps=2, value=4,
                 reversibility='local', verifiable=True)
        d.update(kw)
        p = os.path.join(self.tmp, name + '.json')
        json.dump(d, open(p, 'w'))
        return p

    def test_full_simulated_run(self):
        rc, out, err = self.cli('plan', '2h', '--grok-pct', '30', '--no-sb')
        self.assertIn(rc, (0, 3), err)
        self.assertIn('Sprint plan', out)
        rc, out, err = self.cli('start', '2h', '--grok-pct', '30', '--no-sb')
        self.assertNotEqual(rc, 0, 'a run must never start without the owner words')
        rc, out, err = self.cli('start', '2h', '--words', 'sprint 2h', '--grok-pct', '30', '--no-sb')
        self.assertIn(rc, (0, 3), err)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, 'sprint', 'active.json')))
        bad = self.job('bad', title='send the weekly email to the team')
        rc, out, err = self.cli('route', '--job', bad, '--json', '--no-sb')
        self.assertIn(rc, (0, 3), err)
        r = json.loads(out)
        self.assertEqual(r['route'], 'decision_queue')
        jobs = os.path.join(self.tmp, 'jobs.json')
        json.dump([json.load(open(self.job('a'))), json.load(open(bad)),
                   dict(json.load(open(self.job('lane'))), lane='keys')], open(jobs, 'w'))
        rc, out, err = self.cli('shortlist', '--jobs', jobs, '--json', '--no-sb')
        self.assertIn(rc, (0, 3), err)
        self.assertIn('decision_queue', out)
        self.assertIn('handoff', out)
        rc, out, err = self.cli('status', '--no-sb')
        self.assertIn(rc, (0, 3), err)
        rc, out, err = self.cli('stop', '--reason', 'returned')
        self.assertEqual(rc, 0, err)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'sprint', 'active.json')))
        hist = open(os.path.join(self.tmp, 'sprint', 'history.jsonl')).read()
        self.assertIn('sprint 2h', hist)


if __name__ == '__main__':
    unittest.main()
