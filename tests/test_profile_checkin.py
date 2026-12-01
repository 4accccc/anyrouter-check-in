import json
from unittest.mock import AsyncMock

import httpx
import pytest

import checkin
from utils.config import AccountConfig, AppConfig, ProviderConfig


@pytest.fixture
def profile_api(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	state = {'checked': False, 'posts': 0, 'calls': [], 'login': 'valid', 'post': 'valid', 'status': 'valid'}

	def handle(request):
		path = request.url.path
		state['calls'].append((request.method, path))
		if path == '/api/user/login':
			assert json.loads(request.content) == {'username': 'fixture', 'password': 'fixture-password'}
			if state['login'] == 'html':
				return httpx.Response(200, text='<html>challenge</html>')
			if state['login'] == 'rejected':
				return httpx.Response(200, json={'success': False, 'data': None})
			if state['login'] == 'list':
				return httpx.Response(200, json=[])
			data = {'access_token': 'fixture-token', 'user': {'id': 42, 'username': 'fixture'}}
			if state['login'] == 'wrong_identity':
				data['user']['username'] = 'someone-else'
			if state['login'] == 'missing_token':
				data.pop('access_token')
			return httpx.Response(200, json={'success': True, 'data': data})
		assert request.headers.get('Authorization') == 'Bearer fixture-token'
		assert 'new-api-user' not in request.headers
		if path == '/api/user/self':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'quota': 50000000 + int(state['checked']) * 12500000, 'used_quota': 0}},
			)
		assert path == '/api/user/checkin'
		if request.method == 'POST':
			state['posts'] += 1
			if state['post'] == 'html':
				return httpx.Response(200, text='<html>success challenge</html>')
			if state['post'] == 'unconfirmed':
				return httpx.Response(200, json={'success': True})
			state['checked'] = True
			return httpx.Response(200, json={'success': True})
		if state['status'] == 'unauthorized':
			return httpx.Response(401, json={'success': False})
		if state['status'] == 'html':
			return httpx.Response(200, text='<html>challenge</html>')
		return httpx.Response(
			200,
			json={
				'success': True,
				'data': {
					'enabled': state['status'] != 'disabled',
					'stats': {'checked_in_today': state['checked'] if state['status'] != 'malformed' else 'false'},
				},
			},
		)

	real_client = httpx.Client
	monkeypatch.setattr(
		checkin.httpx, 'Client', lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs)
	)
	return state


def run_profile():
	return checkin.run_check_in_requests(
		{},
		AccountConfig(cookies=None, email='fixture', password='fixture-password', api_user='obsolete'),
		'fixture',
		AppConfig.load_from_env().get_provider('anyrouter'),
	)


def test_new_login_checkin_and_balance(profile_api, capsys):
	success, before, after = run_profile()
	assert success
	assert after['quota'] - before['quota'] == 25
	assert profile_api['checked'] is True
	assert profile_api['posts'] == 1
	output = capsys.readouterr().out
	assert 'fixture-token' not in output and 'fixture-password' not in output


def test_already_checked_in_does_not_post(profile_api):
	profile_api['checked'] = True
	assert run_profile()[0] is True
	assert profile_api['posts'] == 0


@pytest.mark.parametrize('mode', ['html', 'rejected', 'list', 'missing_token', 'wrong_identity'])
def test_invalid_login_stops_before_account_requests(profile_api, mode):
	profile_api['login'] = mode
	assert run_profile()[0] is False
	assert profile_api['calls'] == [('POST', '/api/user/login')]


@pytest.mark.parametrize('mode', ['unauthorized', 'html', 'disabled', 'malformed'])
def test_unknown_status_does_not_submit(profile_api, mode):
	profile_api['status'] = mode
	assert run_profile()[0] is False
	assert profile_api['posts'] == 0


@pytest.mark.parametrize('mode', ['html', 'unconfirmed'])
def test_http_200_without_checked_status_is_failure(profile_api, mode):
	profile_api['post'] = mode
	assert run_profile()[0] is False
	assert profile_api['posts'] == 1


async def test_bearer_without_waf_cookies_can_run(profile_api, monkeypatch):
	config = AppConfig.load_from_env()
	config.providers['anyrouter'].bypass_method = None
	assert (
		await checkin.check_in_account(
			AccountConfig(cookies=None, email='fixture', password='fixture-password'), 0, config
		)
	)[0]


async def test_old_cookies_require_migration(profile_api):
	result = await checkin.check_in_account(
		AccountConfig(cookies={'session': 'old'}, api_user='42'), 0, AppConfig.load_from_env()
	)
	assert result[0] is False
	assert profile_api['calls'] == []


def test_other_provider_retains_session_protocol(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)
	provider = AppConfig.load_from_env().get_provider('agentrouter')
	assert provider.auth_mode == 'session'
	assert provider.check_in_status_path is None
	assert provider.sign_in_path is None
	custom = ProviderConfig.from_dict('custom', {'domain': 'https://example.test'})
	assert custom.sign_in_path == '/api/user/sign_in'
	assert custom.auth_mode == 'session'


@pytest.mark.parametrize('results,exit_code', [([True, True], 0), ([True, False], 1), ([False, False], 1)])
async def test_workflow_fails_if_any_account_fails(monkeypatch, results, exit_code):
	accounts = [AccountConfig(cookies=None, email='fixture', password='fixture-password') for _ in results]
	monkeypatch.setattr(checkin, 'load_accounts_config', lambda: accounts)
	monkeypatch.setattr(checkin, 'load_balance_hash', lambda: None)
	monkeypatch.setattr(
		checkin, 'check_in_account', AsyncMock(side_effect=[(success, None, None) for success in results])
	)
	monkeypatch.setattr(checkin.notify, 'push_message', lambda *args, **kwargs: None)
	with pytest.raises(SystemExit) as exc:
		await checkin.main()
	assert exc.value.code == exit_code


@pytest.mark.parametrize('failure', ['timeout', 'server_error'])
def test_transient_reads_retry_and_recover(monkeypatch, failure):
	calls = []
	delays = []
	monkeypatch.setattr(checkin.time, 'sleep', delays.append)

	def handle(request):
		calls.append(request.method)
		if len(calls) < 3:
			if failure == 'timeout':
				raise httpx.ReadTimeout('temporary', request=request)
			return httpx.Response(503)
		return httpx.Response(200, json={'success': True, 'data': {'quota': 12500000}})

	with httpx.Client(transport=httpx.MockTransport(handle)) as client:
		result = checkin.get_user_info(client, {}, 'https://example.test/api/user/self')
	assert result['success'] is True
	assert calls == ['GET', 'GET', 'GET']
	assert delays == [1, 2]


@pytest.mark.parametrize('status,expected_calls', [(401, 1), (429, 3), (503, 3)])
def test_read_retries_are_bounded_and_do_not_retry_auth(monkeypatch, status, expected_calls):
	calls = []
	monkeypatch.setattr(checkin.time, 'sleep', lambda seconds: None)

	def handle(request):
		calls.append(request.method)
		return httpx.Response(status)

	with httpx.Client(transport=httpx.MockTransport(handle)) as client:
		assert checkin.get_user_info(client, {}, 'https://example.test/api/user/self')['success'] is False
	assert len(calls) == expected_calls
