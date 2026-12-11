"""Real signed login, replay/tenant isolation, encrypted credentials; no exchange I/O."""
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from zeus import PROJECT_ROOT
from zeus.workspace.app import Settings, create_app
from zeus.workspace.accounts import HyperliquidAccounts


class FakeAccounts(HyperliquidAccounts):
    def __init__(self, store):
        self.approved = {}; self.relays = 0
        super().__init__(store, self.exchange)

    def exchange(self, path, data):
        if path == '/exchange':
            self.relays += 1
            self.approved[data['action']['agentAddress'].lower()] = True
            return {'status': 'ok'}
        if data['type'] == 'extraAgents':
            agent = self.store.agent(data['user'])
            return ([{'address': agent['address'], 'validUntil': (time.time()+86400)*1000}]
                    if agent and self.approved.get(agent['address'].lower()) else [])
        return {'balances': [{'coin': 'USDC', 'total': '100', 'hold': '0'}]}


class FakeManager:
    def __init__(self, state_dir, account_context):
        self.state_dir, self.account_context = state_dir, account_context
        self.rows = []; self.obi_procs = {}
        self.outcome = SimpleNamespace(records=lambda: [], procs={}, rotation=SimpleNamespace(close=lambda: None),
                                       stop_now=self.stop_worldcup)

    def get_worldcup_stats(self): return {'bots': self.rows, 'display_bots': self.rows}
    def get_grid_stats(self): return {'bots': []}
    def _session_files(self, **kwargs): return []
    def start_worldcup(self, req):
        row = dict(session_id=uuid.uuid4().hex, market='#101', market_name='Test', config=req.model_dump(),
                   running=True, phase='running', cleanup_confirmed=False, accounting_complete=True,
                   started=time.time(), volume_usd=25, fees=.01, fills=1, net_pnl=-.01, position_usd=0)
        self.rows.append(row); return {'session_id': row['session_id']}
    def stop_worldcup(self, sid=None):
        for row in self.rows:
            if sid is None or row['session_id'] == sid: row.update(running=False, cleanup_confirmed=True, phase='stopped')
    def stop_grid(self, *args): pass
    def start_grid(self, req):
        key = (req.token or 'SP500').strip().upper()
        self.obi_procs[key] = {'safety_file': str(Path(self.state_dir)/'grid.json'), 'proc': None}
        self.grid_started = getattr(self, 'grid_started', []) + [req]
    def reconcile_sessions(self): return {'can_start': True, 'unresolved': []}


class WorkspaceTests(unittest.TestCase):
    def test_workspace_import_is_isolated_from_the_private_dashboard(self):
        code = (
            "import os;"
            "os.environ.pop('WALLET_ADDRESS_OUTCOME', None);"
            "os.environ.pop('ZEUS_WORKSPACE_ONLY', None);"
            "import zeus.workspace.app;"
            "import zeus.server;"
            "assert zeus.server.manager is None, 'legacy manager created';"
            "assert 'WALLET_ADDRESS_OUTCOME' not in os.environ, 'operator env loaded';"
            "print('isolated')"
        )
        env = os.environ.copy()
        env.pop('WALLET_ADDRESS_OUTCOME', None)
        env.pop('ZEUS_WORKSPACE_ONLY', None)
        result = subprocess.run([sys.executable, '-c', code], cwd=PROJECT_ROOT,
                                env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('isolated', result.stdout)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.origin = 'http://127.0.0.1:8081'
        self.app = create_app(Settings(Path(self.temp.name), origin=self.origin, warm_catalogs=False),
                              accounts_factory=FakeAccounts, manager_factory=FakeManager)
        self.a, self.b = Account.create(), Account.create()
        self.client = TestClient(self.app, base_url=self.origin, headers={'Origin': self.origin})

    def tearDown(self):
        self.client.close(); self.app.state.store.engine.dispose(); self.temp.cleanup()

    def login(self, client, account):
        r = client.post('/api/v2/auth/challenge', json={'address': account.address, 'chain_id': 1})
        self.assertEqual(r.status_code, 200, r.text)
        signature = '0x'+Account.sign_message(encode_defunct(text=r.json()['message']), account.key).signature.hex()
        r = client.post('/api/v2/auth/verify', json={'signature': signature})
        self.assertEqual(r.status_code, 200, r.text)
        me = client.get('/api/v2/me').json(); client.headers['X-Zeus-CSRF'] = me['csrf']
        return me, signature

    def authorize(self, client, account):
        r = client.post('/api/v2/agent/prepare', json={}); self.assertEqual(r.status_code, 200, r.text)
        signature = '0x'+Account.sign_message(encode_typed_data(full_message=r.json()['typed_data']), account.key).signature.hex()
        r = client.post('/api/v2/agent/approve', json={'signature': signature})
        self.assertEqual(r.status_code, 200, r.text); self.assertEqual(r.json()['status'], 'ready')

    def test_no_identity_cannot_read_or_control_any_tenant(self):
        self.assertEqual(self.client.get('/api/v2/scanner/observed').status_code, 401)
        self.assertEqual(self.client.get('/api/v2/workspace').status_code, 401)
        self.assertEqual(self.client.post('/api/v2/sessions/x/stop', json={}).status_code, 401)
        self.assertEqual(self.client.get('/api/outcomes/status').status_code, 404)

    def test_manual_outcome_launch_uses_the_selected_market_and_rotation_choice(self):
        self.login(self.client, self.a)
        self.authorize(self.client, self.a)
        response = self.client.post(
            '/api/v2/sessions',
            json={'strategy': 'outcome', 'order_usd': 25, 'position_cap': 200,
                  'selection_mode': 'manual', 'market': '#101', 'side': 'no',
                  'manual_auto_rotate': True},
            headers={'Idempotency-Key': 'manual-outcome-command-1234'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json().get('phase'), 'confirmed', response.text)
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        config = manager.rows[-1]['config']
        self.assertEqual(config['selection_mode'], 'manual')
        self.assertEqual(config['market'], '#101')
        self.assertEqual(config['outcome_side'], 'no')
        self.assertTrue(config['manual_auto_rotate'])
        self.assertTrue(config['auto_rotate'])
        missing = self.client.post(
            '/api/v2/sessions/preview',
            json={'strategy': 'outcome', 'order_usd': 25, 'position_cap': 200,
                  'selection_mode': 'manual'})
        self.assertEqual(missing.status_code, 400)

    def test_manual_market_stop_is_explicit_and_tenant_scoped(self):
        self.login(self.client, self.a)
        self.authorize(self.client, self.a)
        launch = self.client.post('/api/v2/sessions', json={'strategy':'outcome','order_usd':25,'position_cap':200},
                                  headers={'Idempotency-Key':'market-stop-command-1234'}).json()
        sid = self.client.get('/api/v2/workspace').json()['sessions'][0]['id']
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        with patch.object(manager.outcome, 'stop_now') as market_stop, patch.object(manager, 'stop_worldcup') as maker_stop:
            path = '/api/v2/sessions/'+sid+'/stop'
            self.assertEqual(self.client.post(path, json={'mode':'bad'}).status_code, 422)
            self.assertEqual(self.client.post(path, json={'mode':'cancel_and_market'}, headers={'X-Zeus-CSRF':'wrong'}).status_code, 403)
            self.assertEqual(self.client.post('/api/v2/sessions/foreign/stop', json={'mode':'cancel_and_market'}).status_code, 404)
            market_stop.assert_not_called()
            self.assertEqual(self.client.post(path, json={'mode':'cancel_and_market'}).status_code, 200)
            market_stop.assert_called_once_with(sid)
            maker_stop.assert_not_called()
            self.assertEqual(self.client.post(path, json={}).status_code, 200)
            maker_stop.assert_called_once_with(sid)

    def test_ws_ticket_serves_one_snapshot_and_is_single_use(self):
        self.login(self.client, self.a)
        response = self.client.get('/api/v2/ws-ticket')
        self.assertEqual(response.status_code, 200, response.text)
        ticket = response.json()['ticket']
        with self.client.websocket_connect('/api/v2/ws?ticket='+ticket,
                                           headers={'origin': self.origin}) as ws:
            frame = ws.receive_json()
            self.assertEqual(frame['type'], 'workspace')
            self.assertEqual(frame['owner'], self.a.address.lower())
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect('/api/v2/ws?ticket='+ticket,
                                               headers={'origin': self.origin}) as ws:
                ws.receive_json()

    def test_ws_ticket_requires_login(self):
        self.assertEqual(self.client.get('/api/v2/ws-ticket').status_code, 401)

    def test_config_exposes_configured_ws_origin(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(
                Settings(Path(folder), origin='https://zeusproject.vercel.app',
                         ws_origin='https://3-113-242-142.sslip.io', warm_catalogs=False),
                accounts_factory=FakeAccounts, manager_factory=FakeManager)
            client = TestClient(app, base_url='https://zeusproject.vercel.app')
            try:
                self.assertEqual(client.get('/api/v2/config').json()['ws_origin'],
                                 'wss://3-113-242-142.sslip.io')
            finally:
                client.close()
                app.state.store.engine.dispose()

    def test_config_derives_ws_origin_from_the_api_host(self):
        with tempfile.TemporaryDirectory() as folder:
            app = create_app(
                Settings(Path(folder), origin='https://zeusproject.vercel.app', warm_catalogs=False),
                accounts_factory=FakeAccounts, manager_factory=FakeManager)
            client = TestClient(app, base_url='https://3-113-242-142.sslip.io')
            try:
                self.assertEqual(client.get('/api/v2/config').json()['ws_origin'],
                                 'wss://3-113-242-142.sslip.io')
            finally:
                client.close()
                app.state.store.engine.dispose()

    def test_observed_list_marks_occupied_markets_without_launching(self):
        self.login(self.client, self.a)
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        manager.rows.append(dict(market='#101', running=True, cleanup_confirmed=False))
        with patch('zeus.outcome_flow.scanner.observations', return_value={
            'observed_markets': [dict(market='#101', auto_eligible=True, eligibility_reason='Admissible')]
        }):
            response = self.client.get('/api/v2/scanner/observed?side=no&order_usd=110&spread_bps=10')
        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()['observed_markets'][0]
        self.assertFalse(row['auto_eligible'])
        self.assertEqual(row['eligibility_reason'], 'Déjà en session')

    def test_observed_list_distinguishes_a_stopped_unconfirmed_session(self):
        self.login(self.client, self.a)
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        manager.rows.append(dict(market='#101', running=False, cleanup_confirmed=False))
        with patch('zeus.outcome_flow.scanner.observations', return_value={
            'observed_markets': [dict(market='#101', auto_eligible=True, eligibility_reason='Admissible')]
        }):
            response = self.client.get('/api/v2/scanner/observed?side=no&order_usd=110&spread_bps=10')
        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()['observed_markets'][0]
        self.assertFalse(row['auto_eligible'])
        self.assertEqual(row['eligibility_reason'], 'Arrêt non confirmé sur ce marché')

    def test_observed_blocks_only_the_market_with_the_unresolved_leg(self):
        self.login(self.client, self.a)
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        manager.rows.extend([
            dict(market='#101', running=False, cleanup_confirmed=False, started=1,
                 config={'auto_group_id': 'rotation'}),
            dict(market='#202', running=False, cleanup_confirmed=True, started=2,
                 config={'auto_group_id': 'rotation'}),
        ])
        with patch('zeus.outcome_flow.scanner.observations', return_value={
            'observed_markets': [
                dict(market='#101', auto_eligible=True, eligibility_reason='Admissible'),
                dict(market='#202', auto_eligible=True, eligibility_reason='Admissible'),
            ]}):
            response = self.client.get('/api/v2/scanner/observed?side=no&order_usd=110&spread_bps=10')
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row['market']: row for row in response.json()['observed_markets']}
        self.assertFalse(rows['#101']['auto_eligible'])
        self.assertEqual(rows['#101']['eligibility_reason'], 'Arrêt non confirmé sur ce marché')
        self.assertTrue(rows['#202']['auto_eligible'])

    def test_reserve_session_uses_the_latest_record_for_the_market(self):
        from zeus.server import BotManager

        def manager(records):
            instance = BotManager.__new__(BotManager)
            instance.state_dir = Path(self.temp.name)
            instance._corrupt_journals = {}
            instance._scan_session_files = lambda: (records, {})
            return instance

        old = {'session_id': 'old', 'key': 'outcome:#101', 'started': 1.0,
               'cleanup_confirmed': False}
        new = {'session_id': 'new', 'key': 'outcome:#101', 'started': 2.0,
               'cleanup_confirmed': True}
        path = manager([('old.json', old), ('new.json', new)])._reserve_session(
            'outcome:#101', ['#101'], 'outcome')
        self.assertTrue(path and Path(path).exists())
        with self.assertRaisesRegex(RuntimeError, 'Previous session stop not confirmed'):
            manager([('old.json', dict(old, cleanup_confirmed=True)),
                     ('new.json', dict(new, cleanup_confirmed=False))])._reserve_session(
                'outcome:#101', ['#101'], 'outcome')

    def test_workspace_metrics_count_running_sessions_only(self):
        self.login(self.client, self.a)
        self.authorize(self.client, self.a)
        self.client.post('/api/v2/sessions', json={'strategy': 'outcome', 'order_usd': 25, 'position_cap': 200},
                         headers={'Idempotency-Key': 'metrics-running-only-1234'})
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        manager.rows[0].update(volume_usd=10, net_pnl=1, fees=0, fills=2)
        manager.rows.append(dict(manager.rows[0], session_id='stopped-unconfirmed', running=False,
                                 cleanup_confirmed=False, volume_usd=99, net_pnl=99, fills=9))
        self.app.state.runtimes.invalidate(self.a.address.lower())
        metrics = self.client.get('/api/v2/workspace').json()['metrics']
        self.assertEqual(metrics['active'], 1)
        self.assertEqual(metrics['volume_usd'], 10)
        self.assertEqual(metrics['fills'], 2)

    def test_login_signed_message_cookie_and_logout(self):
        me, _ = self.login(self.client, self.a)
        self.assertEqual(me['wallet'], self.a.address.lower())
        self.assertNotIn('private', json.dumps(me))
        self.assertEqual(self.client.post('/api/v2/auth/logout', json={}).status_code, 200)
        self.assertEqual(self.client.get('/api/v2/me').status_code, 401)

    def test_challenge_is_single_use_even_if_cookie_is_replayed(self):
        response = self.client.post('/api/v2/auth/challenge', json={'address': self.a.address})
        token = self.client.cookies.get('zeus_challenge')
        signature = '0x'+Account.sign_message(encode_defunct(text=response.json()['message']), self.a.key).signature.hex()
        self.assertEqual(self.client.post('/api/v2/auth/verify', json={'signature': signature}).status_code, 200)
        self.client.cookies.set('zeus_challenge', token, path='/api/v2/auth')
        self.assertEqual(self.client.post('/api/v2/auth/verify', json={'signature': signature}).status_code, 400)

    def test_wrong_signer_and_expired_challenge_fail(self):
        r = self.client.post('/api/v2/auth/challenge', json={'address': self.a.address})
        signature = '0x'+Account.sign_message(encode_defunct(text=r.json()['message']), self.b.key).signature.hex()
        self.assertEqual(self.client.post('/api/v2/auth/verify', json={'signature': signature}).status_code, 401)
        self.client.post('/api/v2/auth/challenge', json={'address': self.a.address})
        with self.app.state.store.engine.begin() as db:
            db.execute(self.app.state.store.challenges.update().values(expires=0))
        self.assertEqual(self.client.post('/api/v2/auth/verify', json={'signature': signature}).status_code, 400)

    def test_origin_csrf_and_extra_owner_cannot_bypass_auth(self):
        self.login(self.client, self.a)
        self.assertEqual(self.client.post('/api/v2/agent/prepare', json={}, headers={'Origin':'https://other.invalid'}).status_code, 403)
        self.assertEqual(self.client.post('/api/v2/agent/prepare', json={}, headers={'X-Zeus-CSRF':'wrong'}).status_code, 403)
        body = {'strategy':'outcome','order_usd':25,'position_cap':200,'owner': self.b.address}
        self.assertEqual(self.client.post('/api/v2/sessions', json=body).status_code, 422)

    def test_agents_encrypted_and_signatures_bound_to_owner(self):
        self.login(self.client, self.a)
        prep = self.client.post('/api/v2/agent/prepare', json={}).json()
        secret = self.app.state.store.agent(self.a.address.lower(), secret=True)['private_key']
        self.assertNotIn(secret, json.dumps(prep))
        self.assertNotIn(secret.encode(), (Path(self.temp.name)/'workspace.db').read_bytes())
        wrong = '0x'+Account.sign_message(encode_typed_data(full_message=prep['typed_data']), self.b.key).signature.hex()
        self.assertEqual(self.client.post('/api/v2/agent/approve', json={'signature':wrong}).status_code, 400)
        self.authorize(self.client, self.a)

    def test_metamask_v4_signature_matches_server_domain(self):
        self.login(self.client, self.a)
        prepared = self.client.post('/api/v2/agent/prepare', json={}).json()
        typed = prepared['typed_data']
        helper = Path(__file__).with_name('sign_agent_v4.cjs')
        result = subprocess.run(['node', str(helper)], input=json.dumps({'typed': typed, 'key': self.a.key.hex()}),
                                capture_output=True, text=True, check=True)
        signed = json.loads(result.stdout)
        message = encode_typed_data(full_message=typed)
        from hyperliquid.utils.signing import sign_inner, user_signed_payload
        # sign_agent forces the SDK's default chain; browser wallets use Arbitrum.
        sdk = sign_inner(self.a, user_signed_payload(typed['primaryType'],
                         typed['types'][typed['primaryType']], dict(prepared['approval'])))
        raw = bytes.fromhex(signed['valid'][2:])
        self.assertEqual(sdk, {'r': hex(int.from_bytes(raw[:32], 'big')),
                               's': hex(int.from_bytes(raw[32:64], 'big')), 'v': raw[64]})
        # The former missing-domain payload reproduces the reported mismatch.
        self.assertNotEqual(Account.recover_message(message, signature=signed['legacy']).lower(), self.a.address.lower())
        self.assertEqual(self.client.post('/api/v2/agent/approve', json={'signature': signed['legacy']}).status_code, 400)
        response = self.client.post('/api/v2/agent/approve', json={'signature': signed['valid']})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'ready')

    def test_two_wallets_same_market_have_isolated_managers_and_streams(self):
        self.login(self.client, self.a); self.authorize(self.client, self.a)
        other = TestClient(self.app, base_url=self.origin, headers={'Origin':self.origin})
        try:
            self.login(other, self.b); self.authorize(other, self.b)
            payload={'strategy':'outcome','order_usd':25,'position_cap':200}
            one=self.client.post('/api/v2/sessions', json=payload, headers={'Idempotency-Key':'a'*32}).json()
            two=other.post('/api/v2/sessions', json=payload, headers={'Idempotency-Key':'b'*32}).json()
            self.assertEqual(one['phase'], 'confirmed', one);self.assertEqual(two['phase'], 'confirmed', two)
            own=self.client.get('/api/v2/workspace').json();foreign=other.get('/api/v2/workspace').json()
            self.assertEqual(len(own['sessions']), 1);self.assertEqual(len(foreign['sessions']), 1)
            self.assertNotEqual(own['sessions'][0]['id'],foreign['sessions'][0]['id'])
            self.assertEqual(other.post('/api/v2/sessions/'+own['sessions'][0]['id']+'/stop',json={}).status_code,404)
            self.assertEqual(other.get('/api/v2/commands/'+'a'*32).status_code,404)
            with self.client.websocket_connect('ws://127.0.0.1:8081/api/v2/ws',headers={'Origin':self.origin}) as ws:
                frame=ws.receive_json();self.assertEqual(frame['owner'],self.a.address.lower())
                self.assertEqual(frame['sessions'][0]['id'],own['sessions'][0]['id'])
        finally: other.close()

    def test_boosted_launch_preserves_size_cap_and_maker_mode(self):
        self.login(self.client, self.a)
        self.authorize(self.client, self.a)
        payload = dict(strategy='outcome', selection_mode='boosted', manual_auto_rotate=False,
                       side='no', order_usd=70, position_cap=120)
        r = self.client.post('/api/v2/sessions', json=payload, headers={'Idempotency-Key':'boosted-launch-test-001'})
        self.assertEqual(r.json()['phase'], 'confirmed', r.text)
        cfg = self.app.state.runtimes.manager(self.a.address.lower()).rows[0]['config']
        self.assertTrue(cfg['boosted'])
        self.assertEqual((cfg['selection_mode'], cfg['exec_mode']), ('auto', 'maker'))
        self.assertEqual((cfg['order_size_usd'], cfg['max_position_usd']), (70, 120))

    def test_idempotent_launch_and_changed_payload_conflict(self):
        self.login(self.client,self.a);self.authorize(self.client,self.a)
        payload={'strategy':'outcome','order_usd':25,'position_cap':200};headers={'Idempotency-Key':'same-command-key-123'}
        first=self.client.post('/api/v2/sessions',json=payload,headers=headers)
        second=self.client.post('/api/v2/sessions',json=payload,headers=headers)
        self.assertEqual(first.json(),second.json());self.assertEqual(len(self.client.get('/api/v2/workspace').json()['sessions']),1)
        self.assertEqual(self.client.post('/api/v2/sessions',json={**payload,'order_usd':50},headers=headers).status_code,400)

    def test_uncertain_launch_is_consumed_and_never_automatically_replayed(self):
        self.login(self.client,self.a)
        with patch.object(self.app.state.runtimes,'launch',side_effect=TimeoutError('offline timeout')) as launch:
            for _ in range(2):
                r=self.client.post('/api/v2/sessions',json={'strategy':'outcome','order_usd':25,'position_cap':200},headers={'Idempotency-Key':'unknown-command-1234'})
                self.assertEqual(r.json()['phase'],'unconfirmed')
            self.assertEqual(launch.call_count,1)

    def test_preview_uses_account_balance_not_agent(self):
        self.login(self.client,self.a)
        p=self.client.post('/api/v2/sessions/preview',json={'strategy':'outcome','order_usd':25,'position_cap':200})
        self.assertEqual(p.json()['account'],self.a.address.lower());self.assertEqual(p.json()['usdc_available'],100)
        self.assertEqual(self.client.post('/api/v2/sessions/preview',json={'strategy':'outcome','order_usd':250,'position_cap':300}).status_code,400)

    def test_production_cannot_start_with_insecure_defaults(self):
        with self.assertRaises(RuntimeError): create_app(Settings(Path(self.temp.name)/'prod',production=True))

    def test_dashboard_does_not_wait_for_the_execution_lock(self):
        self.login(self.client,self.a)
        runtime=self.app.state.runtimes;owner=self.a.address.lower();runtime.manager(owner)
        entered,released=threading.Event(),threading.Event()
        def hold():
            with runtime.tenant_lock(owner): entered.set();released.wait(3)
        thread=threading.Thread(target=hold);thread.start();self.assertTrue(entered.wait(1))
        try:
            start=time.monotonic();snapshot=runtime.snapshot(owner)
            self.assertEqual(snapshot['owner'],owner);self.assertLess(time.monotonic()-start,1)
        finally:released.set();thread.join(3)

    def test_repeated_agent_approval_does_not_relay_twice(self):
        self.login(self.client,self.a)
        prepared=self.client.post('/api/v2/agent/prepare',json={}).json()
        signature='0x'+Account.sign_message(encode_typed_data(full_message=prepared['typed_data']),self.a.key).signature.hex()
        for _ in range(2):self.assertEqual(self.client.post('/api/v2/agent/approve',json={'signature':signature}).status_code,200)
        self.assertEqual(self.app.state.accounts.relays,1)

    def test_uncertain_approval_remains_pending_without_second_relay(self):
        self.login(self.client,self.a)
        prepared=self.client.post('/api/v2/agent/prepare',json={}).json()
        signature='0x'+Account.sign_message(encode_typed_data(full_message=prepared['typed_data']),self.a.key).signature.hex()
        calls=[]
        def uncertain(path,data):
            if path=='/exchange':calls.append(data['nonce']);raise TimeoutError('offline timeout')
            return []
        with patch.object(self.app.state.accounts,'post',side_effect=uncertain):
            self.assertEqual(self.client.post('/api/v2/agent/approve',json={'signature':signature}).status_code,503)
            retry=self.client.post('/api/v2/agent/approve',json={'signature':signature})
            self.assertEqual(retry.json()['status'],'approval_pending')
            self.assertEqual(len(calls),1)

    def test_idle_tenant_managers_are_evicted_at_the_cap(self):
        runtime = self.app.state.runtimes
        runtime.max_managers = 2
        owners = [Account.create().address.lower() for _ in range(3)]
        for owner in owners[:2]:
            runtime.manager(owner)
        runtime.touched[owners[0]] = time.monotonic()-3600
        runtime.manager(owners[2])
        # An idle tenant is dropped instead of growing a thread/cache per
        # self-generated wallet; active ones are never evicted.
        self.assertNotIn(owners[0], runtime.items)
        self.assertIn(owners[2], runtime.items)

    def test_capacity_refuses_new_tenants_instead_of_growing(self):
        from zeus.workspace.runtime import CapacityError
        runtime = self.app.state.runtimes
        runtime.max_managers = 2
        owners = [Account.create().address.lower() for _ in range(3)]
        for owner in owners[:2]:
            runtime.manager(owner)
        # Both managers are recent, so no eviction is safe: refuse instead of
        # growing one thread/cache per wallet without bound.
        with self.assertRaises(CapacityError):
            runtime.manager(owners[2])

    def test_grid_start_requires_a_market_and_spawns_nothing(self):
        self.login(self.client, self.a)
        self.authorize(self.client, self.a)
        body = {'strategy': 'bbo', 'order_usd': 25, 'position_cap': 200, 'market': ''}
        response = self.client.post('/api/v2/sessions', json=body,
                                    headers={'Idempotency-Key': 'missing-market-command'})
        self.assertEqual(response.status_code, 400, response.text)
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        # The empty market used to fall back to SP500 in start_grid and spawn a
        # real worker before the API reported a bogus unconfirmed command.
        self.assertEqual(getattr(manager, 'grid_started', []), [])

    def test_prepare_is_refused_while_a_session_is_running(self):
        self.login(self.client, self.a)
        self.authorize(self.client, self.a)
        launch = self.client.post('/api/v2/sessions',
                                  json={'strategy': 'outcome', 'order_usd': 25, 'position_cap': 200},
                                  headers={'Idempotency-Key': 'prepare-while-running'})
        self.assertEqual(launch.status_code, 200, launch.text)
        # Re-preparing would rotate the signing key under the live worker.
        self.assertEqual(self.client.post('/api/v2/agent/prepare', json={}).status_code, 409)

    def test_prepare_is_allowed_when_the_agent_is_dead_and_sessions_stale(self):
        self.login(self.client, self.a)
        self.authorize(self.client, self.a)
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        manager.rows.append(dict(
            session_id=uuid.uuid4().hex, market='#101', market_name='Test',
            config={}, running=False, phase='blocked', cleanup_confirmed=False,
            accounting_complete=True, started=time.time(), volume_usd=0,
            fees=0, fills=0, net_pnl=0, position_usd=0))
        self.app.state.runtimes.invalidate(self.a.address.lower())
        dead = {'address': '0x0', 'status': 'authorization_required', 'expires': 0}
        with patch.object(self.app.state.accounts, 'verify', return_value=dead):
            # An expired agent cannot sign: re-authorizing is the only way out,
            # so stale unconfirmed sessions must not deadlock the account.
            self.assertEqual(self.client.post('/api/v2/agent/prepare', json={}).status_code, 200)

    def test_prepare_stays_strict_when_the_agent_state_is_unknown(self):
        self.login(self.client, self.a)
        self.authorize(self.client, self.a)
        manager = self.app.state.runtimes.manager(self.a.address.lower())
        manager.rows.append(dict(
            session_id=uuid.uuid4().hex, market='#101', market_name='Test',
            config={}, running=False, phase='blocked', cleanup_confirmed=False,
            accounting_complete=True, started=time.time(), volume_usd=0,
            fees=0, fills=0, net_pnl=0, position_usd=0))
        self.app.state.runtimes.invalidate(self.a.address.lower())
        with patch.object(self.app.state.accounts, 'verify', side_effect=RuntimeError('offline')):
            self.assertEqual(self.client.post('/api/v2/agent/prepare', json={}).status_code, 409)

    def test_only_proven_prelaunch_rejection_can_be_dismissed(self):
        self.login(self.client,self.a)
        body={'strategy':'outcome','order_usd':25,'position_cap':200}
        with patch.object(self.app.state.runtimes,'launch',side_effect=ValueError('No eligible flow')):
            response=self.client.post('/api/v2/sessions',json=body,headers={'Idempotency-Key':'rejected-before-spawn'})
            self.assertEqual(response.json()['phase'],'rejected')
        with patch.object(self.app.state.runtimes,'execution_revision',side_effect=['before','after']), \
             patch.object(self.app.state.runtimes,'launch',side_effect=ValueError('Worker registration uncertain')):
            response=self.client.post('/api/v2/sessions',json=body,headers={'Idempotency-Key':'unknown-after-change'})
            self.assertEqual(response.json()['phase'],'unconfirmed')


if __name__=='__main__': unittest.main()
