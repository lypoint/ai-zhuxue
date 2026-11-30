import datetime as dt
import json
import logging
import os
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from app.db import SessionLocal, engine
from app.models import ActiveTime, HeartbeatReport, Student
from app.security import parse_token
from tests.conftest import h, make_family


def report(seconds=60, ended_at=None):
    return {'report_id': str(uuid.uuid4()), 'seconds': seconds,
            'ended_at': (ended_at or dt.datetime.now(dt.timezone.utc)).isoformat()}


def test_receipt_retry_is_idempotent_and_rejects_mutation(client):
    _, token = make_family(client)
    body = report()
    first = client.post('/chat/heartbeat/reports', headers=h(token), json=body)
    assert first.status_code == 200
    replay = client.post('/chat/heartbeat/reports', headers=h(token), json=body)
    assert replay.status_code == 200 and replay.json()['duplicate']
    assert replay.json()['total_seconds'] == first.json()['total_seconds'] == 60
    assert client.post('/chat/heartbeat/reports', headers=h(token), json={**body, 'seconds': 30}).status_code == 409
    with SessionLocal() as db:
        sid = int(parse_token(token)['sub'])
        assert db.query(HeartbeatReport).filter_by(student_id=sid).count() == 1
        assert sum(r.seconds for r in db.query(ActiveTime).filter_by(student_id=sid)) == 60


def test_offline_replay_splits_midnight_and_keeps_original_days(client, monkeypatch):
    from app.services import heartbeats
    fixed = dt.datetime(2026, 11, 30, 4, tzinfo=dt.timezone.utc)
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed
    monkeypatch.setattr(heartbeats, 'datetime', Clock)
    _, token = make_family(client)
    ended = dt.datetime(2026, 11, 29, 16, 0, 30, tzinfo=dt.timezone.utc)
    response = client.post('/chat/heartbeat/reports', headers=h(token), json=report(60, ended))
    assert response.status_code == 200, response.text
    assert response.json()['credited'] == {'2026-11-29': 30, '2026-11-30': 30}
    with SessionLocal() as db:
        rows = db.query(ActiveTime).filter_by(student_id=int(parse_token(token)['sub'])).all()
        assert {r.day: r.seconds for r in rows} == {'2026-11-29': 30, '2026-11-30': 30}


@pytest.mark.parametrize('change,expected', [
    ({'report_id': None}, 422), ({'ended_at': None}, 422),
    ({'report_id': 'not-a-uuid'}, 422), ({'seconds': True}, 422),
    ({'seconds': 121}, 422), ({'ended_at': '2026-11-30T00:00:00'}, 422),
])
def test_bad_receipts_do_not_add_time(client, change, expected):
    _, token = make_family(client)
    assert client.post('/chat/heartbeat/reports', headers=h(token), json={**report(), **change}).status_code == expected
    with SessionLocal() as db:
        assert db.query(HeartbeatReport).filter_by(student_id=int(parse_token(token)['sub'])).count() == 0


def test_replay_window_and_future_clock_validation(client):
    _, token = make_family(client)
    assert client.post('/chat/heartbeat/reports', headers=h(token), json=report(60,
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8))).status_code == 410
    assert client.post('/chat/heartbeat/reports', headers=h(token), json=report(60,
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1))).status_code == 422


def test_same_report_id_does_not_cross_students_or_devices(client):
    guardian, token = make_family(client)
    _, other = make_family(client)
    body = report()
    assert client.post('/chat/heartbeat/reports', headers=h(token), json=body).status_code == 200
    assert client.post('/chat/heartbeat/reports', headers=h(other), json=body).status_code == 200
    sid = int(parse_token(token)['sub'])
    code = client.post(f'/parent/students/{sid}/rebind-code', headers=h(guardian)).json()['bind_code']
    rebound = client.post('/auth/student/login', json={'bind_code': code, 'installation_id': uuid.uuid4().hex}).json()['token']
    assert client.post('/chat/heartbeat/reports', headers=h(token), json=body).status_code == 401
    assert client.post('/chat/heartbeat/reports', headers=h(rebound), json=body).status_code == 409
    assert client.post('/chat/heartbeat/reports', headers=h(rebound), json=report()).status_code == 200


def test_client_diagnostics_and_failed_requests_are_queryable_without_secrets(client, caplog):
    _, token = make_family(client)
    with caplog.at_level(logging.INFO, logger='app.heartbeat'):
        response = client.post('/chat/heartbeat/reports', headers={**h(token), 'X-Trace-ID': str(uuid.uuid4())}, json=report(121))
        assert response.status_code == 422 and response.headers['x-request-id']
        assert client.post('/chat/heartbeat/reports', headers={'Authorization': 'Bearer invalid-secret'}, json=report()).status_code == 401
        event = {'event': 'retry', 'at': dt.datetime.now(dt.timezone.utc).isoformat(),
                 'report_id': str(uuid.uuid4()), 'pending_seconds': 60, 'status': 429, 'source': 'chat'}
        assert client.post('/chat/heartbeat/diagnostics', headers=h(token), json={'events': [event]}).status_code == 200
    records = [json.loads(r.message) for r in caplog.records if r.name == 'app.heartbeat']
    assert any(r.get('status') == 422 and r['event'] == 'heartbeat_http' for r in records)
    assert any(r.get('status') == 401 for r in records)
    assert any(r.get('client_event') == 'retry' and r['status'] == 429 for r in records)
    assert token not in caplog.text and 'invalid-secret' not in caplog.text
    assert client.post('/chat/heartbeat/diagnostics', headers=h(token), json={'events': [{**event, 'event': 'arbitrary-content'}]}).status_code == 422


def test_migration_preserves_uvicorn_and_application_loggers(tmp_path):
    script = '''
import logging
from logging.config import dictConfig
from uvicorn.config import LOGGING_CONFIG
from alembic import command
from alembic.config import Config
dictConfig(LOGGING_CONFIG)
log = logging.getLogger('app.heartbeat')
log.setLevel(logging.INFO)
command.upgrade(Config('alembic.ini'), 'head')
assert not logging.getLogger('uvicorn.access').disabled
assert not logging.getLogger('uvicorn.error').disabled
assert not log.disabled and log.isEnabledFor(logging.INFO)
log.info('heartbeat_logging_restored')
logging.getLogger('uvicorn.access').info('%s - \"%s %s HTTP/%s\" %d', '127.0.0.1:1', 'POST', '/chat/heartbeat/reports', '1.1', 200)
'''
    env = {**os.environ, 'DATABASE_URL': f'sqlite:///{tmp_path / "migration.db"}', 'ENV': 'test'}
    result = subprocess.run([sys.executable, '-c', script], cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'heartbeat_logging_restored' in result.stderr
    assert '/chat/heartbeat/reports' in result.stdout + result.stderr


@pytest.mark.skipif(engine.dialect.name != 'postgresql', reason='PostgreSQL receipt serialization')
def test_concurrent_replays_only_add_seconds_once(client):
    _, token = make_family(client)
    body = report()
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.post('/chat/heartbeat/reports', headers=h(token), json=body), range(2)))
    assert all(r.status_code == 200 for r in responses)
    assert sorted(r.json()['duplicate'] for r in responses) == [False, True]
    with SessionLocal() as db:
        assert sum(r.seconds for r in db.query(ActiveTime).filter_by(student_id=int(parse_token(token)['sub']))) == 60


def test_access_log_omits_search_text_and_temporary_query_credentials():
    from app.heartbeat_logging import AccessLogPrivacyFilter
    record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0,
        '%s - "%s %s HTTP/%s" %d', ('127.0.0.1', 'GET', '/chat/sessions?q=private-study-text&token=secret', '1.1', 200), None)
    assert AccessLogPrivacyFilter().filter(record)
    assert '/chat/sessions HTTP/' in record.getMessage()
    assert 'private-study-text' not in record.getMessage() and 'secret' not in record.getMessage()


def test_rate_limit_rejection_still_has_heartbeat_diagnostic(client, caplog, monkeypatch):
    from app import ratelimit
    _, token = make_family(client)
    monkeypatch.setattr(ratelimit.settings, 'env', 'prod')
    monkeypatch.setattr(ratelimit, '_hit', lambda *args: False)
    with caplog.at_level(logging.INFO, logger='app.heartbeat'):
        response = client.post('/chat/heartbeat/reports', headers=h(token), json=report())
    assert response.status_code == 429 and response.headers['x-request-id']
    assert any(json.loads(r.message).get('status') == 429 for r in caplog.records if r.name == 'app.heartbeat')


def test_reliable_route_requires_receipt_fields_while_legacy_clients_keep_working(client):
    _, token = make_family(client)
    assert client.post('/chat/heartbeat/reports', headers=h(token), json={'seconds': 60}).status_code == 422
    assert client.post('/chat/heartbeat', headers=h(token), json={'seconds': 60}).status_code == 200


@pytest.mark.parametrize('purge', [False, True])
def test_child_deletion_removes_receipts_and_prevents_late_replay(client, purge):
    guardian, token = make_family(client)
    sid = int(parse_token(token)['sub'])
    body = report()
    assert client.post('/chat/heartbeat/reports', headers=h(token), json=body).status_code == 200
    response = client.delete(f'/parent/students/{sid}', params={'purge': str(purge).lower()}, headers=h(guardian))
    assert response.status_code == 200, response.text
    assert client.post('/chat/heartbeat/reports', headers=h(token), json=body).status_code == 401
    with SessionLocal() as db:
        assert db.query(HeartbeatReport).filter_by(student_id=sid).count() == 0
