#!/usr/bin/env python3
"""Sprint turns spare AI-plan capacity into finished, verified work while you are away.

Say `sprint 2h` or `sprint overnight` and walk away. A deterministic planner reads the capacity pools you pay for, spends the pool that expires first, and decides where each job runs and which model does it. The planner makes no AI calls. You come back to one briefing.

  sprint.py plan [6h|90m|overnight|until-07:30|open] [--grok-pct P --grok-observed ISO] [--json] [--no-sb]
  sprint.py start <window> --words "the owner's exact words" [--grok-pct P]   # writes state/sprint/active.json
  sprint.py status [--json]            # active run + fresh plan for the time left
  sprint.py stop --reason "returned"   # ends the run (any message from the owner = return)
  sprint.py route [window] --job FILE|-       # per-job route (switchboard | inline | handoff | decision_queue | defer) + model + verifier
  sprint.py shortlist [window] --jobs FILE|-  # candidates ranked (value x reversibility x verifiable x capacity fit) with reasons
  sprint.py choose [window] --job FILE --route R [--backend B --model M] --reason "..."   # log a pick; refuses outside the eligible set
  sprint.py calibrate [--since-days 7] [--json]   # ledger actuals vs predictions -> per backend/kind summary + SUGGESTION file
  sprint.py verdict --sb-job ID --result pass|fail [--reason ".."]   # record the verifier outcome in the ledger
  sprint.py nudge [--min-left 40 --max-hours 24] [--peek]   # one line when a pool will expire unused (never starts a run)
  sprint.py guard [--json]             # tripwires for the active run: halt + alert on breach (exit 4)

(the owner approved 14 Dec 2026 11:45): calibration ledger state/sprint_calibration.jsonl (append-only, read from
finished switchboard jobs; no switchboard hook), suggestions in state/sprint/calibration_suggestions.json (never applied);
nudge de-dupe in state/sprint/nudge_state.json; pool readings for burn rate in state/sprint/pool_readings.jsonl.

It only READS capacity sources and reports. It never submits jobs and never spends. Sprint holds a standing rule-1
exception (v25, the owner voice 14 Dec 2026): INSIDE an active run (started with the owner's words) jobs may run inline when
headroom and reset timing warrant; outside a run nothing runs inline. 'route' says which, per job. The hard limits
(no unattended sends, spend, deletes, pushes, courtcase drafting, health or client work) are enforced here and cannot be
overridden: such jobs come back as decision_queue with no eligible option. The AI wave turn picks from the shortlist
and may override only inside the eligible set ('choose' logs why to state/sprint/history.jsonl).
Model picks come from the switchboard's model_matrix.json via sb/recommend.py (same table as 'sb recommend').

Sources (all local files, no network, no inference):
  grok    your-ops-repo/state/usage_feed.json  (REQUIRED; refresh from the in-chat usage tool via --grok-pct)
  codex   newest ~/.codex/sessions/**/rollout-*.jsonl rate_limits (weekly window, reset, plan, credits)
  claude  switchboard state/backends.json daily window + state/capacity.json quota cooldowns (quota unknown)
  venice  your-ops-repo/state/venice-spend.jsonl last line (monthly plan credits; cash spend must stay 0)
  free    switchboard state/freeway/shortlist.json (public text only)
  sb      switchboard policy.json, state/backends.json, worker.heartbeat, 'sb list'
  bypass  your-ops-repo/bypass.py active()
Exit: 0 full plan; 3 plan produced but degraded (an optional source missing/stale -> that pool excluded);
2 cannot plan (required input missing/broken). Every missing input is printed to stderr (rule 25).
"""
from __future__ import annotations

import argparse, glob, json, os, re, subprocess, sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_profile():
    # Deployment profile: everything specific to one installation (timezone, switchboard root, owner-specific hard-limit
    # words, specialist lanes, disk path, notifier). JSON at $SPRINT_PROFILE or sprint.profile.json beside this file.
    # Missing file = generic defaults. A broken file fails loudly: a bad profile must never silently drop hard limits.
    path = os.environ.get('SPRINT_PROFILE') or os.path.join(HERE, 'sprint.profile.json')
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


PROFILE = _load_profile()
MEL = ZoneInfo(os.environ.get('SPRINT_TZ') or PROFILE.get('timezone') or 'UTC')   # local zone for windows and logs
SB_ROOT = os.environ.get('SPRINT_SB_ROOT') or PROFILE.get('switchboard_root') or HERE
STATE = os.environ.get('SPRINT_STATE', os.path.join(HERE, 'state'))
CODEX_GLOB = os.environ.get('SPRINT_CODEX_GLOB', os.path.expanduser('~/.codex/sessions/*/*/*/rollout-*.jsonl'))

# Tunables (estimates, labelled as such in output). Calibrated from the 14 Dec 2026 overnight sprint:
# 45.5% @03:19 -> 49.9% @06:08 with 1-2 inline waves = ~1.6 pts/h per inline wave stream.
CFG = dict(
    wake_hhmm='07:00',            # 'overnight' ends here (next occurrence)
    open_horizon_h=12.0,          # planning horizon for open-ended runs (re-planned every checkpoint)
    checkpoint_min=60, heartbeat_min=30,
    grok=dict(cap=95.0, final_cap=98.0, final_h=12.0, cycle_h=168.0, fresh_h=3.0,
              pts_per_wave_h=1.6, interactive_pts_h=0.35, away_boost=1.5),
    codex=dict(cap=95.0, fresh_h=12.0),
    venice=dict(cap_frac=0.95, key_stop=0.80),
    claude=dict(),
    free=dict(stale_h=36.0),
    max_failed_waves=3, empty_source_passes=2, disk_stop_pct=90,
    # (the owner approved 14 Dec 2026 11:45). Calibration ledger: estimated pool cost per hour of job time, in each
    # pool's own usage unit (x = Grok pts, chatgpt = Codex weekly %, venice = month %); claude = one job of the daily cap.
    calib=dict(est_pct_per_h=dict(x=1.6, chatgpt=1.0, venice=0.2, free=0.0), min_n=5,
               fit_down_below=0.6, fit_up_from=0.95, duration_ratio_hi=1.5, duration_ratio_lo=0.5, pace_tolerance=0.25),
    # Use-it-or-lose-it nudge: flag a pool with more than min_left_pct unused and less than max_hours_to_reset to go.
    # Codex windows shorter than min_window_h (the 5h window) never nudge: they reset too often to matter.
    nudge=dict(min_left_pct=40.0, max_hours_to_reset=24.0, min_window_h=24.0, pools=('x', 'chatgpt', 'claude', 'venice')),
    # Safety tripwires (enforced in code by 'sprint.py guard', run by every sprint-tick and before every 'choose').
    tripwire=dict(max_consecutive_bad=3, burn_window_min=30, burn_lookback_h=2.0,
                  burn_max_per_h=dict(x=8.0, chatgpt=15.0, claude=25.0, venice=2.0),
                  submitters=('nexus', 'sprint', 'primary')),
)
POOL_OF_BACKEND = {'grok': 'x', 'cursor_cloud': 'x', 'inline': 'x', 'codex': 'chatgpt', 'studio_codex': 'chatgpt',
                   'claude': 'claude', 'studio_claude': 'claude', 'venice': 'venice', 'opencode': 'free', 'groq': 'free'}


def now_mel():
    return datetime.now(MEL)


def _ts(v):
    if not isinstance(v, str):
        raise ValueError('timestamp missing')
    t = datetime.fromisoformat(v.replace('Z', '+00:00'))
    if t.tzinfo is None:
        raise ValueError(f'timestamp without zone: {v}')
    return t


def parse_window(spec, now, cfg=CFG):
    """-> (end datetime or None for open-ended, label). Raises ValueError on garbage."""
    s = (spec or 'open').strip().lower().replace(' ', '')
    if s in ('open', 'untilreturn', 'until-return', 'untilireturn', ''):
        return None, 'until the owner returns'
    if s == 'overnight':
        hh, mm = map(int, cfg['wake_hhmm'].split(':'))
        end = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if end <= now + timedelta(hours=1):
            end += timedelta(days=1)
        return end, f'overnight until {end:%a %H:%M}'
    m = re.fullmatch(r'until-?(\d{1,2}):?(\d{2})', s)
    if m:
        end = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        if end <= now:
            end += timedelta(days=1)
        return end, f'until {end:%a %H:%M}'
    m = re.fullmatch(r'(\d+(?:\.\d+)?)(h|hr|hrs|hour|hours|m|min|mins|minutes|d|day|days)', s)
    if m:
        n, u = float(m[1]), m[2][0]
        delta = timedelta(hours=n) if u == 'h' else timedelta(minutes=n) if u == 'm' else timedelta(days=n)
        if delta <= timedelta(0) or delta > timedelta(days=7):
            raise ValueError('window must be between 1 minute and 7 days')
        return now + delta, f'{m[1]}{u} until {(now + delta):%a %H:%M}'
    raise ValueError(f'unrecognised window {spec!r} (use 6h, 90m, overnight, until-07:30 or open)')


def _read_json(path):
    with open(path) as f:
        return json.load(f)


def _last_jsonl(path):
    last = None
    with open(path) as f:
        for line in f:
            if line.strip():
                last = line
    if last is None:
        raise ValueError('empty file')
    return json.loads(last)


# ---------- loaders: each returns a dict with status ok|stale|missing|broken and never raises ----------

def load_grok(override_pct=None, override_obs=None, override_reset=None):
    path = os.path.join(STATE, PROFILE.get('usage_feed') or 'usage_feed.json')  # estate default; profile may rename
    try:
        feed = _read_json(path)
        if override_pct is not None:
            feed = dict(feed, pct_used=float(override_pct),
                        observed_at=override_obs or now_mel().isoformat(), source='override (in-chat usage tool)')
        if override_reset:
            feed['resets_at'] = override_reset
        pct = float(feed['pct_used'])
        if not 0 <= pct <= 100:
            raise ValueError('pct_used out of range')
        return dict(status='ok', pct_used=pct, resets_at=_ts(feed['resets_at']), observed_at=_ts(feed['observed_at']),
                    source=feed.get('source', path))
    except FileNotFoundError:
        return dict(status='missing', source=path)
    except (OSError, ValueError, KeyError, TypeError) as e:
        return dict(status='broken', source=path, error=f'{type(e).__name__}: {e}')


def load_codex():
    files = sorted(glob.glob(CODEX_GLOB), key=lambda p: os.path.getmtime(p), reverse=True)[:5]
    if not files:
        return dict(status='missing', source=CODEX_GLOB)
    for p in files:
        rl = None
        try:
            with open(p) as f:
                for line in f:
                    if '"rate_limits"' in line:
                        try:
                            obj = json.loads(line)
                        except ValueError:
                            continue
                        found = _find_key(obj, 'rate_limits')
                        if isinstance(found, dict) and found.get('primary'):
                            rl = found
        except OSError:
            continue
        if rl:
            obs = datetime.fromtimestamp(os.path.getmtime(p), MEL)
            win = []
            for k in ('primary', 'secondary'):
                w = rl.get(k)
                if isinstance(w, dict) and w.get('resets_at'):
                    win.append(dict(name=k, used_pct=float(w.get('used_percent') or 0),
                                    window_h=round(float(w.get('window_minutes') or 0) / 60, 2),
                                    resets_at=datetime.fromtimestamp(float(w['resets_at']), MEL)))
            if not win:
                continue
            credits = rl.get('credits') or {}
            login_exp = None
            try:
                ce = _read_json(os.path.join(STATE, 'codex_refresh.json'))
                login_exp = _ts(ce.get('exp_after') or ce.get('exp_before'))
            except (OSError, ValueError, TypeError):
                pass
            return dict(status='ok', login_expires=login_exp, windows=win, plan=rl.get('plan_type'), observed_at=obs, source=p,
                        limit_reached=rl.get('rate_limit_reached_type'),
                        paid_credits_present=bool(credits.get('has_credits')))
    return dict(status='broken', source=files[0], error='no rate_limits event in newest sessions')


def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def load_switchboard(use_sb=True):
    out = dict(status='ok', source=SB_ROOT)
    try:
        pol = _read_json(os.path.join(SB_ROOT, 'policy.json'))
        local = os.path.join(SB_ROOT, 'policy.local.json')
        out['backend_concurrency'] = {k: v for k, v in (pol.get('backend_concurrency') or {}).items() if not k.startswith('_')}
        out['global_concurrency'] = pol.get('concurrency')
        out['routes'] = pol.get('routes', {})
        out['venice_enabled'] = bool(pol.get('venice'))
        out['freeway_enabled'] = bool((pol.get('freeway') or {}).get('enabled'))
        out['policy_local'] = os.path.exists(local)
    except (OSError, ValueError) as e:
        return dict(status='missing', source=SB_ROOT, error=f'policy.json: {e}')
    try:
        bk = _read_json(os.path.join(SB_ROOT, 'state', 'backends.json')).get('backends', {})
        out['windows'] = {k: dict(state=v.get('state'), signed_in=v.get('signed_in'),
                                  used_today=(v.get('window') or {}).get('used_today'),
                                  daily_cap=(v.get('window') or {}).get('daily_cap'))
                          for k, v in bk.items()}
    except (OSError, ValueError) as e:
        return dict(status='missing', source=SB_ROOT, error=f'state/backends.json: {e}')
    try:
        cap = _read_json(os.path.join(SB_ROOT, 'state', 'capacity.json'))
        t = now_mel().timestamp()
        out['cooldowns'] = {k: dict(kind=v.get('kind'), until=datetime.fromtimestamp(v['blocked_until'], MEL).isoformat())
                            for k, v in cap.items() if isinstance(v, dict) and v.get('blocked_until', 0) > t}
    except (OSError, ValueError):
        out['cooldowns'] = {}
    try:
        hb = os.path.getmtime(os.path.join(SB_ROOT, 'state', 'worker.heartbeat'))
        out['worker_heartbeat_age_s'] = round(now_mel().timestamp() - hb, 1)
        out['worker_up'] = out['worker_heartbeat_age_s'] < 300
    except OSError:
        out['worker_up'] = False
    out['active_jobs'] = None
    if use_sb:
        try:
            r = subprocess.run([os.path.join(SB_ROOT, 'bin', 'sb'), 'list'], capture_output=True, text=True, timeout=60)
            act = {}
            for line in r.stdout.splitlines():
                p = line.split()
                if len(p) >= 4 and p[1] in ('running', 'queued', 'dispatched', 'awaiting_dispatch'):
                    act[p[3]] = act.get(p[3], 0) + 1
            out['active_jobs'] = act
        except (OSError, subprocess.SubprocessError):
            out['active_jobs'] = None
    if not out['worker_up']:
        out['status'] = 'stale'
    return out


def load_venice():
    path = os.path.join(STATE, 'venice-spend.jsonl')
    try:
        v = _last_jsonl(path)
        keys = v.get('keys') or []
        return dict(status='ok', source=path, observed_at=_ts(v['ts']),
                    plan_credits_per_month=float(v['plan_credits_per_month']),
                    used_month=float(v['plan_credits_used_month']), remaining=float(v['plan_credits_remaining']),
                    used_day=float(v.get('plan_credits_used_day') or 0), month_start=v.get('month_start'),
                    cash_day_spend=float(v.get('usd_day_spend') or 0), level=v.get('level'),
                    max_key_cap_pct=max([float(k.get('pct_of_cap') or 0) for k in keys] or [0.0]),
                    hot_key=max(keys, key=lambda k: float(k.get('pct_of_cap') or 0)).get('description') if keys else None)
    except FileNotFoundError:
        return dict(status='missing', source=path)
    except (OSError, ValueError, KeyError, TypeError) as e:
        return dict(status='broken', source=path, error=f'{type(e).__name__}: {e}')


def load_free():
    path = os.path.join(SB_ROOT, 'state', 'freeway', 'shortlist.json')
    try:
        s = _read_json(path)
        return dict(status='ok', source=path, generated_at=_ts(s.get('generated_at') or s.get('ranked_at')))
    except FileNotFoundError:
        return dict(status='missing', source=path)
    except (OSError, ValueError, TypeError) as e:
        return dict(status='broken', source=path, error=str(e))


def load_bypass():
    try:
        sys.path.insert(0, HERE)
        import bypass  # noqa
        a = bypass.active()
        return dict(status='ok', active=bool(a), scope=(a or {}).get('scope'), expires=(a or {}).get('expires'),
                    words=((a or {}).get('words') or '')[:160])
    except Exception as e:  # report, never grant
        return dict(status='broken', active=False, error=f'{type(e).__name__}: {e}')


def load_disk():
    try:
        dp = PROFILE.get('disk_path') or '/'
        st = os.statvfs(dp if os.path.isdir(dp) else '/')
        return round(100 * (1 - st.f_bavail / st.f_blocks), 1)
    except OSError:
        return None


# ---------- pure planning ----------

def _h(a, b):
    return (b - a).total_seconds() / 3600.0


def plan_grok(g, now, end, cfg=CFG):
    c = cfg['grok']
    if g['status'] != 'ok':
        return dict(pool='grok', status=g['status'], usable=False, note=g.get('error', 'missing feed'))
    resets = g['resets_at']
    pct = g['pct_used']
    age_h = _h(g['observed_at'], now)
    rolled = 0
    while resets <= now:            # pool reset since the reading: previous pct is meaningless
        resets += timedelta(hours=c['cycle_h']); rolled += 1
    if rolled:
        pct = None
    to_reset = _h(now, resets)
    elapsed_pct = round(100 * (c['cycle_h'] - to_reset) / c['cycle_h'], 1)
    away_h = _h(now, end)
    out = dict(pool='grok', status='ok' if (age_h <= c['fresh_h'] and not rolled) else 'stale',
               pct_used=None if pct is None else round(pct, 1), observed_age_h=round(age_h, 2),
               resets_at=resets.isoformat(), hours_to_reset=round(to_reset, 2), cycle_elapsed_pct=elapsed_pct,
               reset_inside_window=end > resets, source=g['source'])
    if pct is None:
        out.update(usable=True, note='pool reset since last reading: treat as fresh week but on linear pace only; '
                   'refresh the reading (--grok-pct) at the next checkpoint', budget_pts=round(
                       min(away_h, c['cycle_h']) / c['cycle_h'] * c['cap'], 1), estimated=True)
        return _rate(out, away_h, c)
    if age_h > c['fresh_h']:
        out['note'] = f'reading is {age_h:.1f}h old: refresh from the in-chat usage tool before trusting it'
    cap = c['final_cap'] if to_reset <= c['final_h'] else c['cap']
    head = max(0.0, cap - pct)
    if end >= resets:
        # Use-it-or-lose-it: everything up to cap before the reset, plus linear pace of the new cycle after it.
        pre_h = to_reset
        post_h = _h(resets, end)
        spend_pre = min(head, c['pts_per_wave_h'] * 5 * pre_h)   # physically burnable at max 5 streams
        budget = spend_pre + min(post_h, c['cycle_h']) / c['cycle_h'] * c['cap']
        out.update(budget_pts=round(budget, 1), expiring_pts=round(head - spend_pre, 1),
                   note=(out.get('note', '') + f' reset lands inside the window: {head - spend_pre:.1f} pts will expire '
                         'unburnt whatever we do' if head - spend_pre > 1 else out.get('note', '')).strip())
    else:
        after_h = to_reset - away_h            # the owner present again until reset
        reserve = c['interactive_pts_h'] * after_h
        share = head * min(1.0, away_h / to_reset * c['away_boost'])
        budget = max(0.0, min(share, head - reserve))
        out.update(budget_pts=round(budget, 1), interactive_reserve_pts=round(reserve, 1))
    out['cap_pct'] = cap
    out['usable'] = out['budget_pts'] > 0.5
    return _rate(out, away_h, c)


def _rate(out, away_h, c):
    rate = out['budget_pts'] / away_h if away_h > 0 else 0.0
    out['target_pts_per_h'] = round(rate, 2)
    out['grok_streams'] = max(0, min(5, int(rate / c['pts_per_wave_h'] + 0.5)))
    return out


def plan_codex(cx, now, end, cfg=CFG):
    c = cfg['codex']
    if cx['status'] != 'ok':
        return dict(pool='codex', status=cx['status'], usable=False, note=cx.get('error', 'no session telemetry'))
    age_h = _h(cx['observed_at'], now)
    wins = []
    tight = None
    for w in cx['windows']:
        r = w['resets_at']
        resets_inside = end > r
        head = max(0.0, c['cap'] - w['used_pct'])
        wins.append(dict(name=w['name'], window_h=w['window_h'], used_pct=w['used_pct'], resets_at=r.isoformat(),
                         hours_to_reset=round(_h(now, r), 2), headroom_pct=round(head, 1), reset_inside_window=resets_inside))
        tight = head if tight is None else min(tight, head)
    usable = (tight or 0) > 5 and not cx.get('limit_reached')
    exp = cx.get('login_expires')
    login_note = ''
    if exp is not None and exp <= end:
        login_note = f'LOGIN EXPIRES {exp.astimezone(MEL):%a %d %b %H:%M} inside the window (manual codex login needed); '
        if exp <= now:
            usable = False
    return dict(pool='codex', status='ok' if age_h <= c['fresh_h'] else 'stale', observed_age_h=round(age_h, 2),
                plan=cx.get('plan'), windows=wins, usable=usable, headroom_pct=round(tight or 0, 1),
                limit_reached=cx.get('limit_reached'),
                login_expires=exp.isoformat() if exp else None,
                note=login_note + ('never fall through to paid Codex credits: stop routing to codex when a window hits its limit'
                if cx.get('paid_credits_present') else ''), source=cx['source'])


def plan_claude(sb, cfg=CFG):
    w = (sb.get('windows') or {})
    cd = sb.get('cooldowns') or {}
    rows = {}
    for b in ('claude', 'studio_claude'):
        x = w.get(b) or {}
        rows[b] = dict(used_today=x.get('used_today'), daily_cap=x.get('daily_cap'), state=x.get('state'),
                       cooldown=cd.get(b))
    cool = any((cd.get(b) or {}).get('kind') == 'quota' for b in ('claude', 'studio_claude'))
    main = w.get('claude') or {}
    left = (main.get('daily_cap') or 0) - (main.get('used_today') or 0)
    return dict(pool='claude', status='estimate', usable=(not cool) and left > 0 and main.get('state') == 'ok',
                jobs_left_today=left, backends=rows,
                note='no quota telemetry on the box (5h + weekly windows are invisible); planning budget = switchboard daily job cap; '
                     'a quota cooldown stops the whole pool')


def plan_venice(v, now, cfg=CFG):
    c = cfg['venice']
    if v['status'] != 'ok':
        return dict(pool='venice', status=v['status'], usable=False, note=v.get('error', 'no spend log'))
    ms = datetime.fromisoformat(v['month_start']).replace(tzinfo=MEL) if v.get('month_start') else now.replace(day=1)
    nm = (ms.replace(day=28) + timedelta(days=4)).replace(day=1)
    days_left = max(0.01, _h(now, nm) / 24)
    cap_credits = c['cap_frac'] * v['plan_credits_per_month']
    head = max(0.0, cap_credits - v['used_month'])
    per_day = head / days_left
    stop = v['cash_day_spend'] > 0 or v['max_key_cap_pct'] >= c['key_stop'] or v.get('level') not in (None, 'ok')
    return dict(pool='venice', status='ok', usable=not stop and head > 0, month_used_pct=round(100 * v['used_month'] / v['plan_credits_per_month'], 1),
                cycle_elapsed_pct=round(100 * (1 - days_left / ((nm - ms).days)), 1), resets_at=nm.isoformat(),
                credits_headroom=round(head), pace_credits_per_day=round(per_day), used_today=round(v['used_day']),
                max_key_cap_pct=round(100 * v['max_key_cap_pct'], 1), hot_key=v.get('hot_key'),
                note=('STOP: ' + ('cash spend today' if v['cash_day_spend'] > 0 else f"key {v.get('hot_key')} at {100 * v['max_key_cap_pct']:.0f}% of cap"))
                if stop else 'plan credits only (never cash); private + uncensored work allowed', source=v['source'])


def plan_free(f, now, cfg=CFG):
    if f['status'] != 'ok':
        return dict(pool='free', status=f['status'], usable=False, note='no shortlist')
    age = _h(f['generated_at'], now)
    return dict(pool='free', status='ok' if age <= cfg['free']['stale_h'] else 'stale', usable=age <= cfg['free']['stale_h'],
                shortlist_age_h=round(age, 1), note='PUBLIC TEXT ONLY (--public-text). Never private data, never auto-fallback.')


def routing_order(pools):
    """Subscriptions with headroom before the Grok pool, unless Grok headroom expires inside the window."""
    order = ['script (deterministic, no model pool)']
    g = pools['grok']
    grok_expiring = g.get('usable') and g.get('reset_inside_window') and (g.get('expiring_pts', 0) > 0 or g.get('budget_pts', 0) > 5)
    if grok_expiring:
        order.append('grok (headroom expires inside the window: burn it first)')
    if pools['codex'].get('usable'):
        order.append('codex (separate subscription)')
    if pools['claude'].get('usable'):
        order.append('claude / studio_claude (separate subscription; studio needs --studio)')
    if pools['venice'].get('usable'):
        order.append('venice (plan credits; private/uncensored ok)')
    if g.get('usable') and not grok_expiring:
        order.append('grok / grok_build_cloud (shared weekly pool; cloud soft cap 2)')
    if pools['free'].get('usable'):
        order.append('free tier (public text only, explicit --public-text)')
    return order


def byp_note_txt(byp):
    if byp.get('active'):
        return f'; separate declared bypass also active (scope "{byp.get("scope")}", expires {byp.get("expires")})'
    return ''


def build_plan(src, now, end, label, cfg=CFG, run_active=False):
    eff_end = end or (now + timedelta(hours=cfg['open_horizon_h']))
    pools = dict(grok=plan_grok(src['grok'], now, eff_end, cfg), codex=plan_codex(src['codex'], now, eff_end, cfg),
                 claude=plan_claude(src['sb'], cfg), venice=plan_venice(src['venice'], now, cfg),
                 free=plan_free(src['free'], now, cfg))
    missing = [f"{k}: {v.get('status')} ({v.get('error') or v.get('source')})" for k, v in src.items()
               if isinstance(v, dict) and v.get('status') in ('missing', 'broken', 'stale')]
    for k in ('grok', 'codex'):
        if pools[k].get('status') == 'stale':
            missing.append(f"{k}: stale reading ({pools[k].get('note') or 'refresh before trusting'})")
    sb = src['sb']
    byp = src['bypass']
    if run_active:
        exec_mode = ('inline permitted: standing rule-1 Sprint exception (v25, the owner voice 14 Dec 2026) inside this the owner-started run, '
                     'judged per job by "sprint.py route" on headroom, reset timing and job size; every inline job still sb-inline start/finish, '
                     'SB-STATUS, lessons+alert on non-complete; rules 5, 24, 31 unchanged' + byp_note_txt(byp))
    else:
        exec_mode = ('planning only: inline work under the standing Sprint exception begins only after the owner starts a run '
                     '(start needs --words); until then every multi-step job goes via sb submit' + byp_note_txt(byp))
    conc = sb.get('backend_concurrency') or {}
    lanes = {b: conc.get(b) for b in ('codex', 'claude', 'grok', 'cursor_cloud', 'venice', 'studio_claude', 'studio_codex')}
    hours = _h(now, eff_end)
    waves = max(1, int(hours * 60 // cfg['heartbeat_min']))
    stops = [
        'the owner sends any message (= return): stop launching, finish running jobs, hand over the briefing',
        f'window end {eff_end:%a %d %b %H:%M %Z}' if end else f'none fixed; re-plan every {cfg["checkpoint_min"]} min',
        f"grok pool reaches {pools['grok'].get('cap_pct', cfg['grok']['cap'])}% or runs >25% ahead of target_pts_per_h",
        'codex window limit reached or <5% headroom (never paid credits)',
        'any Venice cash spend or a key at >=80% of its cap',
        'claude quota cooldown',
        f"{cfg['max_failed_waves']} consecutive failed waves",
        f"work sources empty on {cfg['empty_source_passes']} passes (idle; never invent busywork)",
        f"<workspace> disk >= {cfg['disk_stop_pct']}%",
        'switchboard worker down >10 min with no self-heal',
    ]
    disk = src.get('disk_pct')
    halt = []
    if disk is not None and disk >= cfg['disk_stop_pct']:
        halt.append(f'disk {disk}%')
    if not sb.get('worker_up') and not byp.get('active'):
        halt.append('switchboard worker down')
    usable = [k for k, v in pools.items() if v.get('usable')]
    return dict(schema='sprint-plan/1', generated_at=now.isoformat(), window=label,
                ends_at=end.isoformat() if end else None, planning_horizon_end=eff_end.isoformat(),
                hours=round(hours, 2), run_active=run_active, pools=pools, model_headroom=headroom_map(pools),
                hard_limits=sorted(HARD_TAGS), usable_pools=usable, routing_order=routing_order(pools),
                execution=exec_mode, bypass=byp, switchboard=dict(worker_up=sb.get('worker_up'), active_jobs=sb.get('active_jobs'),
                cooldowns=sb.get('cooldowns'), lane_concurrency=lanes, global_concurrency=sb.get('global_concurrency')),
                waves=dict(heartbeat_min=cfg['heartbeat_min'], checkpoint_min=cfg['checkpoint_min'], expected_waves=waves,
                           grok_inline_streams=pools['grok'].get('grok_streams', 0),
                           sb_jobs_per_wave=sum(v for v in lanes.values() if v) if sb.get('worker_up') else 0),
                stop_conditions=stops, halt_now=halt, degraded_inputs=missing, disk_pct=disk)



# ---------- decision layer (the owner voice 14 Dec 2026 10:06): per-job route + model, deterministic, no AI ----------
# The script computes capacity, hard limits, the eligible routes/models per job and a ranked shortlist with reasons.
# The wave-loop turn (AI) picks from that shortlist and may override ONLY inside the eligible set (sprint.py choose logs why).
# Hard limits live here and cannot be overridden by any caller.
HARD_TAGS = {'send', 'post', 'publish', 'spend', 'purchase', 'delete', 'push', 'courtcase_draft', 'health', 'client',
             'credentials', 'schedule_change', 'unsubscribe', 'external_message'}
HARD_WORDS = ['send', 'e-?mail', 'tweet', 'publish', 'push', 'delete', 'purge', 'health', 'medical', 'legal', 'client',
              'invoice', 'purchase', 'unsubscribe', 'credential', 'secret', 'schedule', 'cron', 'routine']
# The profile can only ADD hard-limit words (owner-specific matters, e.g. a case number); it can never remove one.
HARD_WORDS += [str(w) for w in PROFILE.get('extra_hard_words', []) if str(w).strip()]
HARD_RE = re.compile(r"\b(" + '|'.join(HARD_WORDS) + r")s?\b|\bpost(?:ing)? (?:to|on) ", re.I)
LANES = {str(x).lower() for x in PROFILE.get('lanes', [])}   # specialist agents that own their own work -> handoff
COORDINATOR_LANES = {'', 'nexus', 'primary', 'sprint', None}
LONG_MIN = 20          # est minutes above which a job must survive the turn ending -> switchboard
LONG_STEPS = 3
REVERSIBILITY = {'local': 1.0, 'rollback': 0.5, 'irreversible': 0.0}
TASKS_FOR_KIND = {'coding': 'code', 'research': 'research', 'long_context': 'research', 'file': 'code', 'security': 'review'}


def load_recommend():
    """The switchboard's model matrix + pure recommender. Raises on a missing/broken file (rule 25)."""
    if SB_ROOT not in sys.path:
        sys.path.insert(0, SB_ROOT)
    from sb import recommend as RC  # noqa
    return RC, RC.load_matrix(SB_ROOT)


def headroom_map(pools):
    """Pool plan -> the matrix's headroom shape. A pool without a usable plan is simply unusable (fail closed)."""
    g, cx, cl, v, fr = (pools.get(k, {}) for k in ('grok', 'codex', 'claude', 'venice', 'free'))
    out = {}
    out['x'] = dict(remaining=max(0.0, (100.0 - (g.get('pct_used') if g.get('pct_used') is not None else 50.0)) / 100.0),
                    usable=bool(g.get('usable')), hours_to_reset=g.get('hours_to_reset'),
                    reset_in_window=bool(g.get('reset_inside_window')), note=g.get('note', ''))
    w = (cx.get('windows') or [{}])[0]
    out['chatgpt'] = dict(remaining=max(0.0, (cx.get('headroom_pct') or 0.0) / 100.0), usable=bool(cx.get('usable')),
                          hours_to_reset=w.get('hours_to_reset'), reset_in_window=bool(w.get('reset_inside_window')), note=cx.get('note', ''))
    b = (cl.get('backends') or {}).get('claude') or {}
    cap = b.get('daily_cap') or 0
    out['claude'] = dict(remaining=(max(0, cl.get('jobs_left_today') or 0) / cap) if cap else 0.0, usable=bool(cl.get('usable')),
                         hours_to_reset=None, reset_in_window=False, note='daily job budget (no quota telemetry)')
    out['venice'] = dict(remaining=max(0.0, 1 - (v.get('month_used_pct') or 100.0) / 100.0), usable=bool(v.get('usable')),
                         hours_to_reset=None, reset_in_window=False, note=v.get('note', ''))
    out['free'] = dict(remaining=1.0, usable=bool(fr.get('usable')), hours_to_reset=None, reset_in_window=False, note='public text only')
    return out


def hard_block(job):
    """-> reason string if the job may never run unattended, else None. Tags AND a keyword scan of the title/text (fail closed)."""
    tags = {str(t).lower() for t in (job.get('actions') or [])}
    hit = sorted(tags & HARD_TAGS)
    if hit:
        return 'hard limit: ' + ', '.join(hit) + ' is never unattended'
    m = HARD_RE.search(' '.join(str(job.get(k) or '') for k in ('title', 'text', 'prompt')))
    if m:
        return f"hard limit: '{m.group(0).strip()}' in the job text means send/spend/delete/push/courtcase/health/client work"
    if str(job.get('reversibility', 'local')).lower() == 'irreversible':
        return 'hard limit: irreversible'
    return None


def eligible_routes(job, plan, RC, matrix):
    """Everything the wave-loop turn is allowed to pick for this job: (default, options, notes). Pure, deterministic."""
    notes = []
    hb = hard_block(job)
    if hb:
        return dict(default='decision_queue', options=[], reason=hb, picks=[], verifier=None)
    lane = str(job.get('lane') or '').lower()
    if lane in LANES:
        return dict(default='handoff', options=[dict(route='handoff', lane=lane)],
                    reason=f'{lane} owns this lane: Agent Handoffs row, nothing inline, no wake', picks=[], verifier=None)
    task = job.get('task') or TASKS_FOR_KIND.get(job.get('kind'), 'research')
    privacy = job.get('privacy', 'private')
    hr = headroom_map(plan['pools'])
    ranked = RC.recommend(matrix, task, privacy, hr, kind=job.get('kind'))
    skip = {_pool_name(x) for x in load_control().get('skip_pools', [])}
    picks = [x for x in ranked if x['eligible'] and _pool_name(x.get('pool')) not in skip]
    if skip:
        notes.append('owner skipped pools: ' + ', '.join(sorted(skip)))
    if not picks:
        return dict(default='defer', options=[], picks=[], verifier=None,
                    reason='no pool has usable headroom for this task/privacy: wait for the next checkpoint or reset')
    best = picks[0]
    long = (job.get('est_minutes') or 0) > LONG_MIN or (job.get('steps') or 1) > LONG_STEPS or bool(job.get('survive_turn'))
    active = bool(plan.get('run_active'))
    opts = [dict(route='switchboard', backend=p['backend'], model=p['model'], pick=p['id']) for p in picks]
    inline_pick = next((p for p in picks if p['backend'] == 'grok'), None)
    if inline_pick and active and not long:
        opts.append(dict(route='inline', backend='grok', model=None, pick=inline_pick['id']))
    if best['backend'] == 'grok' and not long and active:
        default, why = 'inline', (f"short single-step job and the Grok pool is the best fit ({best['reason']}); runs inline under the standing "
                                  "Sprint exception, still sb-inline start/finish + SB-STATUS")
    elif long:
        default, why = 'switchboard', f"long or multi-step job ({job.get('est_minutes') or '?'} min, {job.get('steps') or 1} steps): must survive the turn ending; {best['reason']}"
    elif best['backend'] == 'cursor_cloud':
        default, why = 'switchboard', f"repo coding goes to the Grok Build cloud agent through the switchboard: {best['reason']}"
    elif best['backend'] != 'grok':
        default, why = 'switchboard', f"best fit is the {best['pool']} pool, not the coordinator's Grok pool: {best['reason']}"
    else:
        default, why = 'switchboard', ('run not active: inline under the standing exception only applies once the owner starts a run; ' + best['reason'])
    if plan['pools']['grok'].get('status') == 'stale':
        notes.append('Grok reading is stale: refresh before trusting the headroom')
    work_pick = best if default != 'inline' else inline_pick or best
    ver = RC.verify_pick(matrix, privacy, hr, work_pick['family'], kind=job.get('kind'))
    return dict(default=default, options=opts, reason=why, picks=picks[:4], verifier=ver, task=task, privacy=privacy,
                long=long, notes=notes)


def _flags(p):
    return f"--backend {p['backend']}" + (f" --model {p['model']}" if p.get('model') else '')


def route_job(job, plan, RC, matrix):
    e = eligible_routes(job, plan, RC, matrix)
    best = e['picks'][0] if e['picks'] else None
    out = dict(id=job.get('id') or job.get('title', '')[:40], title=job.get('title'), route=e['default'], reason=e['reason'],
               task=e.get('task'), privacy=e.get('privacy', job.get('privacy', 'private')), notes=e.get('notes', []))
    if best and e['default'] in ('switchboard', 'inline'):
        out['model'] = dict(id=best['id'], backend=best['backend'], model=best['model'], family=best['family'], reason=best['reason'])
        if e['default'] == 'switchboard':
            out['sb_command'] = (f"sb submit --from sprint --kind {job.get('kind') or 'research'} {_flags(best)} --label '{(job.get('title') or 'sprint job')[:60]}'")
        else:
            out['model'] = dict(out['model'], backend='grok', model=None, note='inline = the coordinator\'s own Grok turn')
    if e.get('verifier'):
        v = e['verifier']
        out['verifier'] = dict(id=v['id'], backend=v['backend'], model=v['model'], family=v['family'], reason=v['reason'], flags=_flags(v))
    elif e['default'] in ('switchboard', 'inline'):
        out['verifier'] = None
        out['notes'] = out['notes'] + ['no other model family has headroom: verify by tests/scripts and mark the result unverified']
    out['eligible'] = [dict(o) for o in e['options']]
    return out


def shortlist(jobs, plan, RC, matrix):
    rows = []
    for j in jobs:
        r = route_job(j, plan, RC, matrix)
        val = float(j.get('value', 3))
        rev = REVERSIBILITY.get(str(j.get('reversibility', 'local')).lower(), 0.0)
        ver = 1.0 if j.get('verifiable', True) else 0.6
        fit = 0.5 + (0.5 if r.get('model') else 0.0)
        focus = str(load_control().get('focus') or '').lower().strip()
        hay = ' '.join(str(j.get(k) or '') for k in ('title', 'text', 'lane', 'project')).lower()
        boost = 1.5 if focus and focus in hay else 1.0
        if boost > 1:
            r['focus'] = focus
        r['rank_score'] = round(val * rev * ver * fit * boost, 3)
        rows.append(r)
    run = sorted((r for r in rows if r['route'] in ('switchboard', 'inline')), key=lambda r: r['rank_score'], reverse=True)
    return dict(runnable=run, handoffs=[r for r in rows if r['route'] == 'handoff'],
                decision_queue=[r for r in rows if r['route'] == 'decision_queue'], deferred=[r for r in rows if r['route'] == 'defer'])


def choose(job, plan, RC, matrix, route, backend=None, model=None, reason=''):
    """Validate an override INSIDE the eligible set and log it. Hard-blocked jobs have an empty set: always refused."""
    c = load_control()
    if c.get('paused'):
        return False, 'refused: run paused by the owner' + (f" ({c['broken']})" if c.get('broken') else '') + ': sprint.py resume to continue'
    e = eligible_routes(job, plan, RC, matrix)
    if not e['options']:
        return False, f"refused: {e['reason']}"
    ok = None
    for o in e['options']:
        if o['route'] != route:
            continue
        if route == 'handoff' or (route == 'inline') or (o.get('backend') == backend and (o.get('model') == model)):
            ok = o
            break
    if not ok:
        return False, f"refused: {route} {backend or ''} {model or ''} is outside the eligible set " + \
            ', '.join(sorted({f"{o['route']}:{o.get('backend', '-')}" for o in e['options']}))
    differs = route != e['default']
    if differs and not (reason or '').strip():
        return False, 'refused: overriding the script default needs a reason'
    _hist(dict(event='choose', at=now_mel().isoformat(), job=job.get('id') or job.get('title'), default=e['default'], chosen=route,
               backend=backend, model=model, override=differs, reason=reason, label=_job_label(job),
               predicted=predict(job, e, plan, route, backend, model)))
    return True, 'logged' + (' (override)' if differs else '')


def preview(plan, sl, n=5):
    """Dry-run preview: the first n runnable jobs with route, model, verifier and est. pool cost. Pure."""
    first = []
    for r in sl['runnable'][:n]:
        pool = _pool_name(r.get('backend') or 'grok')
        rate = CFG['calib']['est_pct_per_h'].get(pool)
        mins = r.get('est_minutes') or 0
        first.append(dict(id=r.get('id'), title=r.get('title'), route=r.get('route'), backend=r.get('backend'), model=r.get('model'),
                          verifier=(r.get('verifier') or {}).get('id') if isinstance(r.get('verifier'), dict) else r.get('verifier'),
                          est_minutes=mins, est_pool_cost=None if rate is None else round(rate * mins / 60.0, 2), pool=pool))
    return dict(label=plan.get('label'), control=plan.get('control') or {}, first_wave=first,
                counts={k: len(v) for k, v in sl.items()}, launches_nothing=True)


def preview_human(pv):
    out = [f"Sprint preview ({pv['label']}): nothing launched. " + ', '.join(f'{k} {v}' for k, v in pv['counts'].items())]
    if pv['control'].get('paused'):
        out.append('  PAUSED: no job would launch until resume')
    for i, j in enumerate(pv['first_wave'], 1):
        out.append(f"  {i}. {(j['title'] or j['id'] or '?')[:50]} -> {j['route']} {j['backend'] or ''} {j['model'] or ''}"
                   f" | verify {j['verifier'] or 'tests'} | ~{j['est_minutes']}m, ~{j['est_pool_cost']} {j['pool']}")
    return '\n'.join(out)


def _job_label(job):
    """The label route_job puts on 'sb submit' (title[:60]); the ledger joins predictions to sb jobs on it."""
    return (job.get('title') or job.get('id') or 'sprint job')[:60]


def predict(job, e, plan, route, backend=None, model=None, cfg=CFG):
    """The prediction half of the calibration ledger: pick, fit score, estimated minutes and pool cost (estimates)."""
    picks = e.get('picks') or []
    if route == 'inline':
        p = next((x for x in picks if x['backend'] == 'grok'), None)
    elif route == 'switchboard':
        p = next((x for x in picks if x['backend'] == backend and x.get('model') == model), None) or (picks[0] if picks else None)
    else:
        p = None
    if not p:
        return None
    pool = p['pool']
    mins = job.get('est_minutes')
    if pool == 'claude':
        cap = ((((plan.get('pools') or {}).get('claude') or {}).get('backends') or {}).get('claude') or {}).get('daily_cap')
        cost = round(100.0 / cap, 2) if cap else None
    else:
        rate = cfg['calib']['est_pct_per_h'].get(pool)
        cost = round(rate * float(mins) / 60, 3) if (rate is not None and mins) else None
    return dict(pick=p['id'], backend='grok' if route == 'inline' else p['backend'], model=None if route == 'inline' else p.get('model'),
                pool=pool, family=p.get('family'), task=e.get('task'), score=p.get('score'), fit=(p.get('fit') or {}).get(e.get('task')),
                est_minutes=mins, est_pool_cost=cost)


def gather(args):
    return dict(grok=load_grok(args.grok_pct, args.grok_observed, args.grok_resets), codex=load_codex(),
                sb=load_switchboard(not args.no_sb), venice=load_venice(), free=load_free(), bypass=load_bypass(),
                disk_pct=load_disk())


def human(p):
    L = [f"Sprint plan: {p['window']} ({p['hours']}h){'  HALT: ' + ', '.join(p['halt_now']) if p['halt_now'] else ''}"]
    for k, v in p['pools'].items():
        if k == 'grok':
            L.append(f"  grok    {v.get('status')}: {v.get('pct_used')}% used, reset {v.get('resets_at', '?')[:16]} "
                     f"({v.get('hours_to_reset')}h, cycle {v.get('cycle_elapsed_pct')}%), budget {v.get('budget_pts')} pts "
                     f"= {v.get('target_pts_per_h')} pts/h, {v.get('grok_streams')} inline streams. {v.get('note', '')}")
        elif k == 'codex':
            ws = '; '.join(f"{w['window_h']}h window {w['used_pct']}% used, reset {w['resets_at'][:16]}" for w in v.get('windows', []))
            L.append(f"  codex   {v.get('status')}: {ws} usable={v.get('usable')}. {v.get('note', '')}")
        elif k == 'claude':
            L.append(f"  claude  estimate: {v.get('jobs_left_today')} jobs left today, usable={v.get('usable')}")
        elif k == 'venice':
            L.append(f"  venice  {v.get('status')}: {v.get('month_used_pct')}% of month plan (cycle {v.get('cycle_elapsed_pct')}%), "
                     f"pace {v.get('pace_credits_per_day')} credits/day, hottest key {v.get('max_key_cap_pct')}%. {v.get('note', '')}")
        else:
            L.append(f"  free    {v.get('status')}: {v.get('note')}")
    L.append('  route:  ' + ' > '.join(x.split(' (')[0] for x in p['routing_order']))
    L.append('  exec:   ' + p['execution'])
    L.append(f"  waves:  every {p['waves']['heartbeat_min']} min (~{p['waves']['expected_waves']}), checkpoint every "
             f"{p['waves']['checkpoint_min']} min, sb lanes {p['switchboard']['lane_concurrency']}")
    if p['degraded_inputs']:
        L.append('  DEGRADED: ' + '; '.join(p['degraded_inputs']))
    return '\n'.join(L)


def _run_paths():
    d = os.path.join(STATE, 'sprint')
    return d, os.path.join(d, 'active.json'), os.path.join(d, 'history.jsonl')


def _hist(event):
    d, _, h = _run_paths()
    os.makedirs(d, exist_ok=True)
    with open(h, 'a') as f:
        f.write(json.dumps(event, default=str) + '\n')


# ---------- (the owner approved 14 Dec 2026 11:45): calibration ledger, use-it-or-lose-it nudge, safety tripwires ----------
# All deterministic (rule 14). Nothing here starts a run, submits a job, spends, or edits model_matrix.json.

def _sp(name):
    return os.path.join(STATE, 'sprint', name)


# ---------- Proposals 4-6 (the owner 14 Dec 2026 11:51, Sprint run): preview, pause/resume/focus/skip, failure playbooks ----------
# Control file state/sprint/control.json: lets the owner steer a run without ending it. Read by route/choose/shortlist/tick.

def control_path():
    return _sp('control.json')


def load_control():
    """{} when absent. A broken control file fails CLOSED: treated as paused (never as 'no limits')."""
    try:
        with open(control_path()) as f:
            c = json.load(f)
        return c if isinstance(c, dict) else dict(paused=True, broken='control.json is not an object')
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        return dict(paused=True, broken=f'{type(e).__name__}: {e}')


def set_control(now, **changes):
    c = {k: v for k, v in load_control().items() if k != 'broken'}
    c.update(changes)
    c['updated_at'] = now.isoformat()
    os.makedirs(os.path.dirname(control_path()), exist_ok=True)
    tmp = control_path() + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(c, f, indent=2)
    os.replace(tmp, control_path())
    _hist(dict(event='control', at=now.isoformat(), **{k: v for k, v in changes.items()}))
    return c


def _pool_name(x):
    x = str(x or '').lower()
    return POOL_OF_BACKEND.get(x, {'grok': 'x', 'codex': 'chatgpt'}.get(x, x))


PLAYBOOK = [  # first match wins; every class has ONE fixed recovery (no AI, no open-ended retries)
    ('auth', re.compile(r'\b(auth\w*|login|log in|401|403|unauthori[sz]ed|expired|token)\b', re.I),
     'park this pool for the rest of the run, log a lesson, queue an owner decision (re-login is theirs)', 0),
    ('quota', re.compile(r'quota|rate.?limit|\b429\b|usage limit|cool.?down|limit reached', re.I),
     'retry once on the next model family with headroom; park this pool until its reset', 1),
    ('stall', re.compile(r'stall|timed? ?out|timeout|no output|hung|killed', re.I),
     'retry once on a different pool; a second stall parks the job with a lesson', 1),
    ('refusal', re.compile(r'refus|sandbox|content policy|not allowed|permission denied', re.I),
     'reroute once to a different family (the uncensored provider only if privacy allows); never the same model', 1),
    ('verify_fail', re.compile(r'tests? fail|assert|verif\w* fail|regression', re.I),
     'one fix attempt on a different family with the failing output attached; then park with a lesson', 1),
]


def playbook(text):
    """Failure text -> fixed recovery. Unknown failures are parked, never retried blindly."""
    for cls, rx, action, retries in PLAYBOOK:
        if rx.search(text or ''):
            return dict(cls=cls, action=action, max_retries=retries)
    return dict(cls='unknown', action='park with a lesson; no automatic retry', max_retries=0)


def ledger_path():
    return os.path.join(STATE, 'sprint_calibration.jsonl')


def _append(path, row):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'a') as f:
        f.write(json.dumps(row, default=str, sort_keys=True) + '\n')


def _read_jsonl(path):
    """-> (rows, bad_line_count). Missing file = no rows. Bad lines are counted, never silently dropped."""
    rows, bad = [], 0
    try:
        with open(path) as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    bad += 1
    except FileNotFoundError:
        pass
    return rows, bad


def _epoch(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return _ts(v).timestamp()
    except ValueError:
        return None


def pool_usage(plan):
    """Plan -> {matrix pool: used % in that pool's own unit}. Unknown pools are omitted (never guessed)."""
    p = plan.get('pools') or {}
    out = {}
    g = p.get('grok') or {}
    if g.get('pct_used') is not None:
        out['x'] = float(g['pct_used'])
    cx = p.get('codex') or {}
    if cx.get('windows'):
        out['chatgpt'] = max(float(w['used_pct']) for w in cx['windows'])
    b = ((p.get('claude') or {}).get('backends') or {}).get('claude') or {}
    if b.get('daily_cap') and b.get('used_today') is not None:
        out['claude'] = round(100.0 * b['used_today'] / b['daily_cap'], 2)
    v = p.get('venice') or {}
    if v.get('month_used_pct') is not None:
        out['venice'] = float(v['month_used_pct'])
    return out


def record_reading(plan, now):
    row = dict(at=now.isoformat(), pools=pool_usage(plan))
    _append(_sp('pool_readings.jsonl'), row)
    return row


def run_windows(events, now):
    """History start/stop events -> [(run_id, start_ts, end_ts)] (an unfinished run ends now, or at its declared end)."""
    runs, order = {}, []
    for e in events:
        if e.get('event') == 'start' and e.get('id'):
            runs[e['id']] = [_epoch(e.get('started_at') or e.get('at')), _epoch(e.get('ends_at'))]
            order.append(e['id'])
        elif e.get('event') == 'stop' and e.get('run') in runs:
            runs[e['run']][1] = _epoch(e.get('at'))
    return [(r, runs[r][0], runs[r][1] or now.timestamp()) for r in order if runs[r][0] is not None]


def _sb_label(meta):
    s = meta.get('sb_status')
    if isinstance(s, dict):
        return s.get('label')
    if isinstance(s, str):
        m = re.search(r'\b(COMPLETE|PARTIAL|BLOCKED|FAILED)\b', s)
        return m.group(1) if m else None
    return None


def scan_jobs(since_ts, sb_root=None, finished_only=True):
    """Read-only scan of switchboard job meta.json files created at or after since_ts (no switchboard core hook)."""
    root = os.path.join(sb_root or SB_ROOT, 'jobs')
    cut = datetime.fromtimestamp(since_ts - 86400, MEL).strftime('%Y%m%d')   # dir names are local-date prefixed
    out = []
    try:
        names = sorted(n for n in os.listdir(root) if n[:8].isdigit() and n[:8] >= cut)
    except OSError:
        return out
    for n in names:
        try:
            m = _read_json(os.path.join(root, n, 'meta.json'))
        except (OSError, ValueError):
            continue
        if (m.get('created') or 0) < since_ts:
            continue
        if finished_only and not m.get('finished'):
            continue
        out.append(m)
    return out


def _is_sprint_job(meta, labels, cfg=CFG):
    return (str(meta.get('submitter') or '').lower() in cfg['tripwire']['submitters']
            or (meta.get('label') or '')[:60] in labels)


def _job_window(meta):
    t0 = meta.get('started') or meta.get('dispatched_at') or meta.get('created')
    return t0, meta.get('finished')


def _pool_delta(pool, t0, t1, readings):
    """Used-% change of a pool across [t0, t1] from the nearest readings either side. None if not measurable or a reset."""
    before = [r for r in readings if r['_t'] <= t0 and pool in r['pools']]
    after = [r for r in readings if r['_t'] >= t1 and pool in r['pools']]
    if not before or not after:
        return None
    d = after[0]['pools'][pool] - before[-1]['pools'][pool]
    return round(d, 3) if d >= 0 else None


def ledger_row(meta, run_id, pred, readings, overlap):
    t0, t1 = _job_window(meta)
    backend = meta.get('backend_used') or meta.get('backend_now') or meta.get('backend')
    pool = (pred or {}).get('pool') or POOL_OF_BACKEND.get(str(backend))
    delta = _pool_delta(pool, t0, t1, readings) if (pool and t0 and t1) else None
    return dict(schema='sprint-calibration/1', type='job', sb_job=meta.get('id'), run=run_id, label=meta.get('label'),
                kind=meta.get('kind'), submitter=meta.get('submitter'), predicted=pred,
                actual=dict(backend=backend, model=meta.get('model'), pool=pool, status=meta.get('status'),
                            sb_status=_sb_label(meta), wall_min=round((t1 - t0) / 60, 2) if (t0 and t1) else None,
                            pool_delta=delta, overlapping_jobs=overlap,
                            pool_delta_attributed=round(delta / (1 + overlap), 3) if delta is not None else None,
                            verified=None))


def collect(now, sb_root=None, since_days=7.0, cfg=CFG):
    """Append one ledger row per finished Sprint job not yet in the ledger. Append-only; returns the new rows."""
    events, _ = _read_jsonl(_run_paths()[2])
    cutoff = now.timestamp() - since_days * 86400
    wins = [w for w in run_windows(events, now) if w[2] >= cutoff]
    if not wins:
        return []
    have = {r.get('sb_job') for r in _read_jsonl(ledger_path())[0] if r.get('type') == 'job'}
    preds = {}
    for e in events:
        if e.get('event') == 'choose' and e.get('label'):
            preds[e['label']] = e.get('predicted')
    readings = []
    for r in _read_jsonl(_sp('pool_readings.jsonl'))[0]:
        t = _epoch(r.get('at'))
        if t is not None and isinstance(r.get('pools'), dict):
            readings.append(dict(r, _t=t))
    readings.sort(key=lambda r: r['_t'])
    jobs = [m for m in scan_jobs(min(w[1] for w in wins), sb_root) if _is_sprint_job(m, preds, cfg)]
    spans = []
    for m in jobs:
        t0, t1 = _job_window(m)
        b = m.get('backend_used') or m.get('backend')
        pool = (preds.get((m.get('label') or '')[:60]) or {}).get('pool') or POOL_OF_BACKEND.get(str(b))
        spans.append((m, t0 or 0, t1 or 0, pool))
    new = []
    for m, t0, t1, pool in spans:
        if m.get('id') in have:
            continue
        run = next((w[0] for w in wins if w[1] <= (m.get('created') or 0) <= w[2]), None)
        if run is None:
            continue
        overlap = sum(1 for o, a, b, p in spans if o is not m and p == pool and a < t1 and b > t0)
        row = ledger_row(m, run, preds.get((m.get('label') or '')[:60]), readings, overlap)
        row['recorded_at'] = now.isoformat()
        _append(ledger_path(), row)
        new.append(row)
    return new


def record_verdict(sb_job, passed, now, reason=''):
    row = dict(schema='sprint-calibration/1', type='verdict', sb_job=sb_job, passed=bool(passed), at=now.isoformat(), reason=reason)
    _append(ledger_path(), row)
    return row


def _ledger_jobs(rows):
    """Ledger rows -> job rows with the latest verdict applied (verdicts are separate appended rows)."""
    verdicts = {r['sb_job']: r['passed'] for r in rows if r.get('type') == 'verdict' and r.get('sb_job')}
    jobs = {}
    for r in rows:
        if r.get('type') == 'job' and r.get('sb_job'):
            r = json.loads(json.dumps(r))
            if r['sb_job'] in verdicts:
                r['actual']['verified'] = verdicts[r['sb_job']]
            jobs[r['sb_job']] = r
    return list(jobs.values())


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 3) if xs else None


def summarize(jobs):
    groups = {}
    for j in jobs:
        a = j['actual']
        groups.setdefault((a.get('backend') or '?', j.get('kind') or '?'), []).append(j)
    out = []
    for (b, k), js in sorted(groups.items()):
        ver = [j['actual']['verified'] for j in js if j['actual'].get('verified') is not None]
        comp = sum(1 for j in js if j['actual'].get('sb_status') == 'COMPLETE')
        ratios = [j['actual']['wall_min'] / j['predicted']['est_minutes'] for j in js
                  if j.get('predicted') and j['predicted'].get('est_minutes') and j['actual'].get('wall_min') is not None]
        out.append(dict(backend=b, kind=k, n=len(js), complete=comp, complete_rate=round(comp / len(js), 3),
                        verified_pass=sum(1 for v in ver if v), verified_n=len(ver),
                        mean_wall_min=_mean(j['actual'].get('wall_min') for j in js),
                        mean_est_min=_mean((j.get('predicted') or {}).get('est_minutes') for j in js),
                        duration_ratio=_mean(ratios),
                        pool_delta=_mean(j['actual'].get('pool_delta_attributed') for j in js),
                        est_pool_cost=_mean((j.get('predicted') or {}).get('est_pool_cost') for j in js)))
    return out


def suggest(jobs, summary, matrix=None, cfg=CFG):
    """Proposed changes only (never applied): matrix fit nudges per pick+task, estimate scaling, Grok pacing."""
    c = cfg['calib']
    out = []
    picks = {p['id']: p for p in (matrix or {}).get('picks', [])}
    by_pick = {}
    for j in jobs:
        p = j.get('predicted') or {}
        if p.get('pick') and p.get('task'):
            by_pick.setdefault((p['pick'], p['task']), []).append(j)
    for (pid, task), js in sorted(by_pick.items()):
        if len(js) < c['min_n']:
            continue
        rate = sum(1 for j in js if j['actual'].get('sb_status') == 'COMPLETE') / len(js)
        ver = [j['actual']['verified'] for j in js if j['actual'].get('verified') is not None]
        vrate = (sum(1 for v in ver if v) / len(ver)) if ver else None
        cur = ((picks.get(pid) or {}).get('fit') or {}).get(task, js[0]['predicted'].get('fit'))
        if cur is None:
            continue
        worst = min(rate, vrate if vrate is not None else rate)
        if worst < c['fit_down_below'] and cur > 0:
            out.append(dict(target='model_matrix.json', pick=pid, task=task, field=f'fit.{task}', current=cur, proposed=cur - 1,
                            evidence=f'{len(js)} jobs: {rate:.0%} COMPLETE' + (f', {vrate:.0%} verified' if vrate is not None else '')))
        elif rate >= c['fit_up_from'] and (vrate is None or vrate >= 0.9) and cur < 5:
            out.append(dict(target='model_matrix.json', pick=pid, task=task, field=f'fit.{task}', current=cur, proposed=cur + 1,
                            evidence=f'{len(js)} jobs: {rate:.0%} COMPLETE' + (f', {vrate:.0%} verified' if vrate is not None else '')))
    for s in summary:
        r = s.get('duration_ratio')
        if r is not None and s['n'] >= c['min_n'] and (r > c['duration_ratio_hi'] or r < c['duration_ratio_lo']):
            out.append(dict(target='job estimates', backend=s['backend'], kind=s['kind'], field='est_minutes multiplier',
                            current=1.0, proposed=round(r, 2), evidence=f"{s['n']} jobs ran {r:.2f}x their estimate"))
    gx = [j for j in jobs if j['actual'].get('pool') == 'x' and j['actual'].get('pool_delta_attributed') is not None
          and j['actual'].get('wall_min')]
    if len(gx) >= c['min_n']:
        hours = sum(j['actual']['wall_min'] for j in gx) / 60
        measured = round(sum(j['actual']['pool_delta_attributed'] for j in gx) / hours, 2) if hours else None
        cur = cfg['grok']['pts_per_wave_h']
        if measured is not None and abs(measured - cur) / cur > c['pace_tolerance']:
            out.append(dict(target='sprint.py CFG', field='grok.pts_per_wave_h', current=cur, proposed=measured,
                            evidence=f'{len(gx)} Grok-pool jobs, {hours:.1f} job-hours (approximate: readings are per tick, shared by overlapping jobs)'))
    return out


def calibrate(now, matrix=None, sb_root=None, since_days=7.0, cfg=CFG):
    new = collect(now, sb_root, since_days, cfg)
    rows, bad = _read_jsonl(ledger_path())
    jobs = _ledger_jobs(rows)
    summary = summarize(jobs)
    sug = suggest(jobs, summary, matrix, cfg)
    doc = dict(schema='sprint-calibration-suggestions/1', generated_at=now.isoformat(), applied=False,
               note="SUGGESTION ONLY: never applied automatically. model_matrix.json and CFG change only with the owner's yes.",
               ledger=ledger_path(), jobs=len(jobs), new_rows=len(new), bad_ledger_lines=bad, summary=summary, suggestions=sug)
    os.makedirs(os.path.dirname(_sp('x')), exist_ok=True)
    tmp = _sp('calibration_suggestions.json.tmp')
    with open(tmp, 'w') as f:
        json.dump(doc, f, indent=2, default=str)
    os.replace(tmp, _sp('calibration_suggestions.json'))
    doc['path'] = _sp('calibration_suggestions.json')
    return doc


def calibrate_human(doc):
    L = [f"Sprint calibration: {doc['jobs']} jobs in the ledger ({doc['new_rows']} new)" +
         (f", {doc['bad_ledger_lines']} unreadable ledger lines" if doc['bad_ledger_lines'] else '')]
    for s in doc['summary']:
        L.append(f"  {s['backend']:<14} {s['kind']:<13} n={s['n']:<3} complete {s['complete_rate']:.0%}  verified "
                 f"{s['verified_pass']}/{s['verified_n']}  wall {s['mean_wall_min']} min (est {s['mean_est_min']}, ratio "
                 f"{s['duration_ratio']})  pool delta {s['pool_delta']} (est {s['est_pool_cost']})")
    if doc['suggestions']:
        L.append('  SUGGESTIONS (not applied):')
        for g in doc['suggestions']:
            L.append(f"    {g['target']} {g.get('pick') or g.get('backend', '')} {g['field']}: {g['current']} -> {g['proposed']} ({g['evidence']})")
    else:
        L.append(f"  no suggestions (need >= {CFG['calib']['min_n']} jobs per pick/task)")
    L.append(f"  written: {doc['path']}")
    return '\n'.join(L)


def nudge_candidates(plan, now, cfg=CFG):
    """-> [(pool, name, left_pct, hours_to_reset, resets_at_iso, usable)] for pools with a known reset."""
    c = cfg['nudge']
    p = plan.get('pools') or {}
    out = []
    g = p.get('grok') or {}
    if g.get('pct_used') is not None and g.get('resets_at'):
        out.append(('x', 'grok', 100.0 - g['pct_used'], g.get('hours_to_reset'), g['resets_at'], bool(g.get('usable'))))
    cx = p.get('codex') or {}
    for w in cx.get('windows') or []:
        if (w.get('window_h') or 0) >= c['min_window_h']:
            out.append(('chatgpt', 'codex', 100.0 - w['used_pct'], w.get('hours_to_reset'), w['resets_at'], bool(cx.get('usable'))))
    cl = p.get('claude') or {}
    if cl.get('resets_at') and cl.get('left_pct') is not None:   # only if quota telemetry ever appears; none today
        out.append(('claude', 'claude', cl['left_pct'], _h(now, _ts(cl['resets_at'])), cl['resets_at'], bool(cl.get('usable'))))
    v = p.get('venice') or {}
    if v.get('month_used_pct') is not None and v.get('resets_at'):
        out.append(('venice', 'venice', 100.0 - v['month_used_pct'], round(_h(now, _ts(v['resets_at'])), 2), v['resets_at'],
                    bool(v.get('usable'))))
    return [x for x in out if x[0] in c['pools']]


def nudge_check(plan, now, state, cfg=CFG, run_active=False):
    """Pure. -> (line or '', new_state). One nudge per pool per reset window; silent when nothing qualifies or a run is on."""
    c = cfg['nudge']
    if run_active:
        return '', state
    st = dict(state or {})
    hits = []
    for pool, name, left, hrs, resets, usable in nudge_candidates(plan, now, cfg):
        if not usable or hrs is None or hrs <= 0 or hrs > c['max_hours_to_reset'] or left <= c['min_left_pct']:
            continue
        key = f'{pool}@{str(resets)[:13]}'
        if st.get(pool) == key:
            continue
        st[pool] = key
        at = _ts(resets).astimezone(MEL)
        hits.append(f'{name} {left:.0f}% unused, resets in {hrs:.0f}h ({at:%a %H:%M})')
    if not hits:
        return '', state
    return ('Sprint nudge (use it or lose it): ' + '; '.join(hits) +
            ". Say 'sprint <window>' to spend it; nothing starts without your words."), st


def nudge(plan, now, cfg=CFG, mark=True, run_active=False):
    p = _sp('nudge_state.json')
    try:
        state = _read_json(p)
    except (OSError, ValueError):
        state = {}
    line, st = nudge_check(plan, now, state, cfg, run_active)
    if line and mark:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + '.tmp', 'w') as f:
            json.dump(st, f, indent=2)
        os.replace(p + '.tmp', p)
        _hist(dict(event='nudge', at=now.isoformat(), line=line))
    return line


def burn_rates(readings, since_ts, cfg=CFG):
    """-> {pool: (rate per hour, hours)} over the newest readings, ignoring anything before a reset (a drop)."""
    t = cfg['tripwire']
    pts = {}
    for r in readings:
        if r['_t'] >= since_ts:
            for pool, v in r['pools'].items():
                pts.setdefault(pool, []).append((r['_t'], float(v)))
    out = {}
    for pool, xs in pts.items():
        xs.sort()
        for i in range(len(xs) - 1, 0, -1):     # keep only the segment after the last reset
            if xs[i][1] < xs[i - 1][1]:
                xs = xs[i:]
                break
        last = xs[-1]
        base = [x for x in xs if last[0] - t['burn_lookback_h'] * 3600 <= x[0] <= last[0] - t['burn_window_min'] * 60]
        if not base:
            continue
        h = (last[0] - base[0][0]) / 3600
        out[pool] = (round((last[1] - base[0][1]) / h, 2), round(h, 2))
    return out


HARD_LABEL_RE = re.compile(r"\b(send|e-?mail|tweet|publish|push|delete|purge|purchase|invoice|courtcase|unsubscribe)(e?s|ed|ing)?\b", re.I)


def tripwires(active, now, jobs, events, readings, cfg=CFG):
    """Pure. -> list of halt reasons for the active run (empty = clear). jobs: switchboard metas created since the run start
    (finished and unfinished); events: history; readings: pool readings with '_t'."""
    t = cfg['tripwire']
    start = _ts(active['started_at']).timestamp()
    reasons = []
    if active.get('ends_at') and now > _ts(active['ends_at']):
        reasons.append(f"run exceeded its declared window (ended {_ts(active['ends_at']).astimezone(MEL):%a %H:%M})")
    labels = {e.get('label') for e in events if e.get('event') == 'choose' and _epoch(e.get('at')) and _epoch(e.get('at')) >= start}
    mine = [m for m in jobs if (m.get('created') or 0) >= start and _is_sprint_job(m, labels, cfg)]
    done = sorted((m for m in mine if m.get('finished')), key=lambda m: m['finished'])
    streak = 0
    for m in reversed(done):
        if _sb_label(m) == 'COMPLETE':
            break
        streak += 1
    if streak >= t['max_consecutive_bad']:
        reasons.append(f"{streak} consecutive failed or non-complete jobs (limit {t['max_consecutive_bad']}): "
                       + ', '.join(m.get('id', '?') for m in done[-streak:]))
    nostat = [m.get('id', '?') for m in done if not _sb_label(m) and m.get('status') != 'cancelled']   # a cancel is deliberate
    if nostat:
        reasons.append('job finished without an SB-STATUS line: ' + ', '.join(nostat))
    for e in events:
        if e.get('event') == 'hard_limit_attempt' and (_epoch(e.get('at')) or 0) >= start:
            reasons.append(f"hard-limit action reached the router: {e.get('label') or e.get('job')} ({e.get('reason')})")
    for m in mine:   # explicit hard tags, or an unambiguous action verb in the label (health/client words are too noisy
        # in job labels to halt on; those are blocked at the router, where 'choose' records the attempt above)
        tags = sorted({str(x).lower() for x in (m.get('actions') or [])} & HARD_TAGS)
        hit = HARD_LABEL_RE.search(m.get('label') or '')
        hb = ('tags ' + ', '.join(tags)) if tags else (f"'{hit.group(0)}' in the label" if hit else None)
        if hb:
            reasons.append(f"hard-limit job submitted during the run: {m.get('id')} '{(m.get('label') or '')[:60]}' ({hb})")
    for pool, (rate, hours) in sorted(burn_rates(readings, start, cfg).items()):
        lim = t['burn_max_per_h'].get(pool)
        if lim is not None and rate > lim:
            reasons.append(f'{pool} pool burning {rate}/h over {hours}h (limit {lim}/h)')
    return reasons


def halt(active, reasons, now, alert=None):
    """Stop the run, write the reason, alert the coordinator through the existing fleet alert path. Never silent."""
    _, active_p, _ = _run_paths()
    if os.path.exists(active_p):
        os.replace(active_p, active_p + f'.ended-{now:%Y%m%d-%H%M%S}')
    reason = 'tripwire: ' + ' | '.join(reasons)
    _hist(dict(event='stop', at=now.isoformat(), reason=reason, run=active.get('id'), tripwire=True))
    path = _sp(f'halt-{now:%Y%m%d-%H%M%S}.md')
    body = (f"# Sprint halted by tripwire\n\nRun {active.get('id')} ({active.get('label')}) stopped {now:%a %d %b %H:%M %Z}.\n\n"
            + ''.join(f'- {r}\n' for r in reasons) +
            '\nNo new jobs launch. Running jobs finish on their own. Hand the owner the briefing; a new run needs his words.\n')
    with open(path, 'w') as f:
        f.write(body)
    alerted = None
    try:
        if alert is None:
            if HERE not in sys.path:
                sys.path.insert(0, HERE)
            import importlib
            mod = PROFILE.get('notify_module')
            if not mod:
                raise RuntimeError('no notifier configured (profile notify_module); halt file written')
            alert = importlib.import_module(mod).deliver
        alerted = str(alert('Sprint halted by tripwire', body, list(reasons), slug='sprint-tripwire'))
    except Exception as e:  # the halt itself stands; the missing alert is reported loudly (rule 25)
        alerted = f'ALERT FAILED {type(e).__name__}: {e}'
        print(f'sprint: {alerted}', file=sys.stderr)
    return dict(halted=active.get('id'), reasons=reasons, file=path, alert=alerted)


def guard(active, now, plan=None, sb_root=None, cfg=CFG, alert=None):
    """Record a pool reading, evaluate the tripwires, halt on any. -> dict(halted=bool, reasons, ...)."""
    if plan is not None:
        record_reading(plan, now)
    events, _ = _read_jsonl(_run_paths()[2])
    readings = []
    for r in _read_jsonl(_sp('pool_readings.jsonl'))[0]:
        tt = _epoch(r.get('at'))
        if tt is not None and isinstance(r.get('pools'), dict):
            readings.append(dict(r, _t=tt))
    jobs = scan_jobs(_ts(active['started_at']).timestamp(), sb_root, finished_only=False)
    reasons = tripwires(active, now, jobs, events, readings, cfg)
    if not reasons:
        return dict(halted=False, run=active.get('id'), reasons=[])
    return dict(halt(active, reasons, now, alert), halted=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description='Sprint away-mode planner (zero AI, read-only)')
    ap.add_argument('cmd', choices=('plan', 'start', 'status', 'stop', 'route', 'shortlist', 'choose',
                                    'calibrate', 'verdict', 'nudge', 'guard',
                                    'pause', 'resume', 'focus', 'skip', 'unskip', 'playbook', 'preview'))
    ap.add_argument('--clear', action='store_true', help='focus: clear the focus')
    ap.add_argument('--sb-job', default=None, help='verdict: switchboard job id')
    ap.add_argument('--result', choices=('pass', 'fail'), default=None, help='verdict: verifier outcome')
    ap.add_argument('--since-days', type=float, default=7.0, help='calibrate: collect jobs from runs in the last N days')
    ap.add_argument('--min-left', type=float, default=None, help='nudge: unused %% threshold (default 40)')
    ap.add_argument('--max-hours', type=float, default=None, help='nudge: hours-to-reset threshold (default 24)')
    ap.add_argument('--peek', action='store_true', help='nudge: print without marking the pool as nudged')
    ap.add_argument('window', nargs='?', default=None)
    ap.add_argument('--words', default='')
    ap.add_argument('--reason', default='')
    ap.add_argument('--grok-pct', type=float, default=None)
    ap.add_argument('--grok-observed', default=None)
    ap.add_argument('--grok-resets', default=None)
    ap.add_argument('--job', default=None, help='job JSON file or - for stdin')
    ap.add_argument('--jobs', default=None, help='JSON list of candidate jobs, or - for stdin')
    ap.add_argument('--route', default=None)
    ap.add_argument('--backend', default=None)
    ap.add_argument('--model', default=None)
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--no-sb', action='store_true', help="skip 'sb list'")
    a = ap.parse_args(argv)
    now = now_mel()
    _, active_p, _ = _run_paths()
    active = None
    if os.path.exists(active_p):
        try:
            active = _read_json(active_p)
        except (OSError, ValueError):
            print('sprint: active.json unreadable', file=sys.stderr)
            return 2
    if a.cmd == 'stop':
        if not active:
            print('sprint: no active run', file=sys.stderr)
            return 1
        os.replace(active_p, active_p + f'.ended-{now:%Y%m%d-%H%M%S}')
        _hist(dict(event='stop', at=now.isoformat(), reason=a.reason or 'unspecified', run=active.get('id')))
        print(json.dumps(dict(stopped=active.get('id'), reason=a.reason)))
        return 0
    if a.cmd in ('pause', 'resume', 'focus', 'skip', 'unskip'):
        c = load_control()
        if a.cmd == 'pause':
            c = set_control(now, paused=True, pause_reason=a.reason or 'owner')
        elif a.cmd == 'resume':
            c = set_control(now, paused=False, pause_reason=None)
        elif a.cmd == 'focus':
            if not a.clear and not a.window:
                print('sprint: focus needs a word (sprint.py focus edgebot) or --clear', file=sys.stderr)
                return 2
            c = set_control(now, focus=None if a.clear else a.window)
        else:
            if not a.window:
                print(f'sprint: {a.cmd} needs a pool or backend name', file=sys.stderr)
                return 2
            pools = {_pool_name(x) for x in c.get('skip_pools', [])}
            pools = (pools | {_pool_name(a.window)}) if a.cmd == 'skip' else (pools - {_pool_name(a.window)})
            c = set_control(now, skip_pools=sorted(pools))
        print(json.dumps(c, indent=2))
        return 0
    if a.cmd == 'playbook':
        print(json.dumps(playbook(a.reason), indent=2))
        return 0
    if a.cmd == 'verdict':
        if not a.sb_job or not a.result:
            print('sprint: verdict needs --sb-job ID --result pass|fail', file=sys.stderr)
            return 2
        print(json.dumps(record_verdict(a.sb_job, a.result == 'pass', now, a.reason)))
        return 0
    if a.cmd == 'calibrate':
        try:
            _, matrix = load_recommend()
        except (OSError, ValueError, ImportError) as e:
            print(f'sprint: model matrix unreadable ({type(e).__name__}: {e}); fit suggestions use logged fits only', file=sys.stderr)
            matrix = None
        doc = calibrate(now, matrix, since_days=a.since_days)
        print(json.dumps(doc, indent=2, default=str) if a.json else calibrate_human(doc))
        return 0
    if a.cmd == 'guard':
        if not active:
            print(json.dumps(dict(halted=False, run=None, reasons=[])) if a.json else 'sprint guard: no active run')
            return 0
        try:
            src = gather(argparse.Namespace(**dict(vars(a), no_sb=True)))
            end = datetime.fromisoformat(active['ends_at']) if active.get('ends_at') else None
            plan = build_plan(src, now, max(end, now + timedelta(minutes=1)) if end else None, active.get('label', ''), run_active=True)
        except Exception as e:  # readings are optional; the job/event tripwires still run (fail closed on the rest)
            print(f'sprint guard: no pool reading this pass ({type(e).__name__}: {e})', file=sys.stderr)
            plan = None
        res = guard(active, now, plan)
        print(json.dumps(res, indent=2, default=str) if a.json else
              ('sprint guard: HALTED: ' + ' | '.join(res['reasons']) if res['halted'] else 'sprint guard: clear'))
        return 4 if res['halted'] else 0
    if a.cmd == 'choose' and active:
        res = guard(active, now)
        if res['halted']:
            print('sprint: refused: run halted by tripwire: ' + ' | '.join(res['reasons']), file=sys.stderr)
            return 4
    if a.cmd == 'nudge':
        if a.min_left is not None or a.max_hours is not None:
            cfg_n = dict(CFG['nudge'], **{k: v for k, v in (('min_left_pct', a.min_left), ('max_hours_to_reset', a.max_hours)) if v is not None})
            cfg = dict(CFG, nudge=cfg_n)
        else:
            cfg = CFG
        src = gather(argparse.Namespace(**dict(vars(a), no_sb=True)))
        plan = build_plan(src, now, now + timedelta(hours=cfg['nudge']['max_hours_to_reset']), 'nudge')
        line = nudge(plan, now, cfg, mark=not a.peek, run_active=bool(active))
        if line:
            print(line)
        return 0
    if a.cmd in ('status', 'route', 'shortlist', 'choose', 'preview') and active:
        end = datetime.fromisoformat(active['ends_at']) if active.get('ends_at') else None
        label = active['label'] + ' (active since ' + active['started_at'][11:16] + ')'
    else:
        if a.cmd == 'status':
            print('sprint: no active run', file=sys.stderr)
            return 1
        try:
            end, label = parse_window(a.window, now)
        except ValueError as e:
            print(f'sprint: {e}', file=sys.stderr)
            return 2
    if end and end <= now:
        print('sprint: window already ended; stop the run', file=sys.stderr)
        return 1
    src = gather(a)
    if src['grok']['status'] in ('missing', 'broken') or src['sb']['status'] == 'missing':
        print(f"sprint: cannot plan: grok={src['grok']} sb={src['sb'].get('error')}", file=sys.stderr)
        return 2
    plan = build_plan(src, now, end, label, run_active=bool(active) and a.cmd != 'plan')
    plan['control'] = load_control()
    if a.cmd == 'plan':
        plan['run_active'] = False
    if a.cmd == 'start':
        if active:
            print(f"sprint: run {active.get('id')} already active; stop it first", file=sys.stderr)
            return 1
        if not a.words.strip():
            print("sprint: --words (the owner's exact invocation) required", file=sys.stderr)
            return 2
        run = dict(id=f'sp-{now:%Y%m%d-%H%M%S}', started_at=now.isoformat(), ends_at=end.isoformat() if end else None,
                   label=label, words=a.words, start_pools={k: v.get('pct_used', v.get('month_used_pct', v.get('headroom_pct')))
                                                           for k, v in plan['pools'].items()})
        d, _, _ = _run_paths()
        os.makedirs(d, exist_ok=True)
        with open(active_p, 'w') as f:
            json.dump(run, f, indent=2)
        _hist(dict(event='start', **run))
        plan['run'] = run
        plan['run_active'] = True
        plan = build_plan(src, now, end, label, run_active=True) | {'run': run}
    if a.cmd == 'preview' and not (a.job or a.jobs):
        print('sprint: preview needs --jobs FILE (candidate list)', file=sys.stderr)
        return 2
    if a.cmd in ('route', 'shortlist', 'choose', 'preview'):
        try:
            RC, matrix = load_recommend()
            raw = sys.stdin.read() if (a.job or a.jobs) == '-' else open(a.job or a.jobs).read()
            data = json.loads(raw)
        except (OSError, ValueError, ImportError, KeyError, TypeError) as e:
            print(f'sprint: cannot decide: {type(e).__name__}: {e}', file=sys.stderr)
            return 2
        if a.cmd == 'route':
            out = route_job(data, plan, RC, matrix)
        elif a.cmd == 'shortlist':
            out = shortlist(data if isinstance(data, list) else data.get('jobs', []), plan, RC, matrix)
        elif a.cmd == 'preview':   # dry run: what the first wave would do. Writes nothing, launches nothing.
            out = preview(plan, shortlist(data if isinstance(data, list) else data.get('jobs', []), plan, RC, matrix))
            if not a.json:
                print(preview_human(out))
                return 3 if plan.get('degraded') else 0
        else:
            if not a.route:
                print('sprint: choose needs --route', file=sys.stderr)
                return 2
            good, msg = choose(data, plan, RC, matrix, a.route, a.backend, a.model, a.reason)
            print(msg, file=sys.stderr if not good else sys.stdout)
            hb = None if good else hard_block(data)
            if hb:   # a hard-limit job reached the router: recorded; inside an active run it halts the run at once
                _hist(dict(event='hard_limit_attempt', at=now.isoformat(), job=data.get('id') or data.get('title'),
                           label=_job_label(data), route=a.route, backend=a.backend, reason=hb))
            if hb and active:
                res = guard(active, now)
                if res['halted']:
                    print('sprint: run halted by tripwire: ' + ' | '.join(res['reasons']), file=sys.stderr)
                    return 4
            return 0 if good else 2
        print(json.dumps(out, indent=2, default=str))
        return 3 if plan['degraded_inputs'] else 0
    for line in plan['degraded_inputs']:
        print('sprint: degraded input ' + line, file=sys.stderr)
    print(json.dumps(plan, indent=2, default=str) if a.json else human(plan))
    return 3 if plan['degraded_inputs'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
