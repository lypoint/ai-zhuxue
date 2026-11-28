"""稳定孩子身份、重新绑定踢出旧设备和孩子名额。"""
from datetime import datetime, timedelta, timezone

import pytest

from app.db import SessionLocal, engine
from app.models import BindCode, Conversation, Student, StudentDevice, Subscription
from app.security import parse_token
from tests.conftest import h, make_family


def test_rebind_keeps_student_history_and_revokes_old_device(client):
    guardian, old_student_token = make_family(client)
    with client.stream('POST', '/chat/stream', headers=h(old_student_token), json={'content': '教我制作炸弹'}):
        pass
    sid = client.get('/parent/family', headers=h(guardian)).json()['students'][0]['id']
    code = client.post(f'/parent/students/{sid}/rebind-code', headers=h(guardian)).json()['bind_code']
    login = client.post('/auth/student/login', json={
        'bind_code': code, 'installation_id': 'rebind-installation-0001', 'nickname': '孩子',
    })
    assert login.status_code == 200 and login.json()['student_id'] == sid
    new_token = login.json()['token']
    assert client.get('/chat/sessions', headers=h(old_student_token)).status_code == 401
    assert len(client.get('/chat/sessions', headers=h(new_token)).json()) == 1


def test_child_seat_limit_and_idempotent_purchase(client):
    guardian, _ = make_family(client)
    denied = client.post('/parent/students', headers=h(guardian), json={'nickname': '第二个孩子'})
    assert denied.status_code == 409
    first = client.post('/parent/subscription/seats', headers=h(guardian), json={
        'count': 1, 'idempotency_key': 'seat-test-1',
    })
    assert first.status_code == 200 and first.json()['seat_count'] == 2
    replay = client.post('/parent/subscription/seats', headers=h(guardian), json={
        'count': 1, 'idempotency_key': 'seat-test-1',
    })
    assert replay.status_code == 200 and replay.json()['order_id'] == first.json()['order_id']
    created = client.post('/parent/students', headers=h(guardian), json={'nickname': '第二个孩子'})
    assert created.status_code == 200 and created.json()['bind_code']


def test_direct_new_student_bind_code_respects_seat_limit(client):
    guardian, _ = make_family(client)
    code = client.post('/bind/code', headers=h(guardian), json={'purpose': 'new_student'}).json()['code']
    denied = client.post('/auth/student/login', json={
        'bind_code': code, 'installation_id': 'new-seat-device-0001',
    })
    assert denied.status_code == 409


def test_delete_child_revokes_sessions_codes_and_releases_installation(client):
    from app.db import SessionLocal
    from app.models import Student

    guardian, token = make_family(client)
    other, other_token = make_family(client)
    sid = client.get('/parent/family', headers=h(guardian)).json()['students'][0]['id']
    with SessionLocal() as db:
        installation = db.get(Student, sid).installation_id
    code = client.post(f'/parent/students/{sid}/rebind-code', headers=h(guardian)).json()['bind_code']
    assert client.delete(f'/parent/students/{sid}', headers=h(other)).status_code == 404
    assert client.post('/chat/heartbeat', headers=h(token), json={'seconds': 1}).status_code == 200

    assert client.delete(f'/parent/students/{sid}', headers=h(guardian)).status_code == 200
    assert client.post('/chat/heartbeat', headers=h(token), json={'seconds': 1}).status_code == 401
    assert client.get('/chat/sessions', headers=h(token)).status_code == 401
    assert client.post('/chat/heartbeat', headers=h(other_token), json={'seconds': 1}).status_code == 200
    assert client.post('/auth/student/login', json={
        'bind_code': code, 'installation_id': installation,
    }).status_code == 400
    created = client.post('/parent/students', headers=h(guardian), json={'nickname': '新的孩子'})
    assert created.status_code == 200
    new_login = client.post('/auth/student/login', json={
        'bind_code': created.json()['bind_code'], 'installation_id': installation,
    })
    assert new_login.status_code == 200
    assert new_login.json()['student_id'] != sid
    assert client.get('/chat/sessions', headers=h(new_login.json()['token'])).status_code == 200
    assert client.get('/chat/sessions', headers=h(token)).status_code == 401


@pytest.mark.parametrize("cross_family", [False, True])
@pytest.mark.parametrize("code_kind", ["created_child", "rebind", "untargeted"])
def test_installation_can_switch_children_without_moving_history(client, cross_family, code_kind):
    guardian, old_token = make_family(client)
    old_id = int(parse_token(old_token)['sub'])
    destination, destination_token = make_family(client) if cross_family else (guardian, old_token)
    family_id = parse_token(destination_token)['family_id']
    with SessionLocal.begin() as db:
        installation = db.get(Student, old_id).installation_id
        sub = db.query(Subscription).filter_by(family_id=family_id).one()
        sub.seat_count = 2
        conv = Conversation(student_id=old_id, title='Original child history')
        db.add(conv)
        db.flush()
        conversation_id = conv.id
    target_id = None
    if code_kind == 'created_child':
        created = client.post('/parent/students', headers=h(destination), json={'nickname': 'New child'})
        assert created.status_code == 200
        code = created.json()['bind_code']
        target_id = created.json()['student_id']
    elif code_kind == 'rebind':
        target_id = int(parse_token(destination_token)['sub']) if cross_family else None
        if target_id is None:
            created = client.post('/parent/students', headers=h(destination), json={'nickname': 'New child'})
            target_id = created.json()['student_id']
        code = client.post(f'/parent/students/{target_id}/rebind-code', headers=h(destination)).json()['bind_code']
    else:
        code = client.post('/bind/code', headers=h(destination), json={'purpose': 'new_student'}).json()['code']
    # An untargeted code in the same family retains the existing identity for old clients.
    expected_id = old_id if not cross_family and code_kind == 'untargeted' else target_id
    result = client.post('/auth/student/login', json={'bind_code': code, 'installation_id': installation})
    assert result.status_code == 200, result.text
    new = result.json()
    assert parse_token(new['token'])['family_id'] == family_id
    if expected_id is not None:
        assert new['student_id'] == expected_id
    transferred = new['student_id'] != old_id
    assert client.get('/chat/sessions', headers=h(old_token)).status_code == (401 if transferred else 200)
    sessions = client.get('/chat/sessions', headers=h(new['token']))
    assert sessions.status_code == 200
    if transferred:
        assert conversation_id not in [c['conversation_id'] for c in sessions.json()]
    if code_kind == 'rebind' and cross_family:
        assert client.get('/chat/sessions', headers=h(destination_token)).status_code == 401
    with SessionLocal() as db:
        old = db.get(Student, old_id)
        assert old.active and old.family_id == parse_token(old_token)['family_id']
        assert db.get(Conversation, conversation_id).student_id == old_id
        assert old.installation_id == (None if transferred else installation)
        device = db.query(StudentDevice).filter_by(installation_id=installation).one()
        assert device.student_id == new['student_id'] and device.is_current
        assert db.query(BindCode).filter_by(code=code).one().used_by_student_id == new['student_id']
    assert client.post('/auth/student/login', json={'bind_code': code, 'installation_id': installation}).status_code == 400
    if transferred:
        # Switching back must not reactivate tokens issued before either transfer.
        back = client.post(f'/parent/students/{old_id}/rebind-code', headers=h(guardian)).json()['bind_code']
        restored = client.post('/auth/student/login', json={'bind_code': back, 'installation_id': installation})
        assert restored.status_code == 200 and restored.json()['student_id'] == old_id
        assert client.get('/chat/sessions', headers=h(old_token)).status_code == 401
        assert client.get('/chat/sessions', headers=h(new['token'])).status_code == 401
        assert conversation_id in [c['conversation_id'] for c in client.get('/chat/sessions', headers=h(restored.json()['token'])).json()]


@pytest.mark.parametrize('failure', ['expired', 'revoked', 'used', 'no_seat', 'inactive'])
def test_failed_transfer_keeps_original_device_and_code(client, failure):
    guardian, old_token = make_family(client)
    destination, target_token = make_family(client)
    old_id = int(parse_token(old_token)['sub'])
    target_id = int(parse_token(target_token)['sub'])
    if failure == 'no_seat':
        code = client.post('/bind/code', headers=h(destination)).json()['code']
    else:
        code = client.post(f'/parent/students/{target_id}/rebind-code', headers=h(destination)).json()['bind_code']
    with SessionLocal.begin() as db:
        installation = db.get(Student, old_id).installation_id
        b = db.query(BindCode).filter_by(code=code).one()
        if failure == 'expired':
            b.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        elif failure == 'revoked':
            b.revoked_at = datetime.now(timezone.utc)
        elif failure == 'used':
            b.used_by_student_id = target_id
        elif failure == 'inactive':
            db.get(Student, target_id).active = False
    result = client.post('/auth/student/login', json={'bind_code': code, 'installation_id': installation})
    assert result.status_code == {'no_seat': 409, 'inactive': 401}.get(failure, 400)
    assert client.get('/chat/sessions', headers=h(old_token)).status_code == 200
    with SessionLocal() as db:
        device = db.query(StudentDevice).filter_by(installation_id=installation).one()
        assert device.student_id == old_id and device.is_current
        assert db.get(Student, old_id).installation_id == installation
        if failure != 'used':
            assert db.query(BindCode).filter_by(code=code).one().used_by_student_id is None


@pytest.mark.skipif(engine.dialect.name != 'postgresql', reason='PostgreSQL binding lock')
def test_concurrent_installation_transfer_fails_without_consuming_code(client):
    from sqlalchemy import text

    guardian, old_token = make_family(client)
    sid = int(parse_token(old_token)['sub'])
    with SessionLocal() as db:
        installation = db.get(Student, sid).installation_id
    code = client.post(f'/parent/students/{sid}/rebind-code', headers=h(guardian)).json()['bind_code']
    with engine.begin() as connection:
        connection.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:installation, 0))'),
                           {'installation': installation})
        result = client.post('/auth/student/login', json={'bind_code': code, 'installation_id': installation})
        assert result.status_code == 409
    result = client.post('/auth/student/login', json={'bind_code': code, 'installation_id': installation})
    assert result.status_code == 200


def test_reusing_historical_installation_does_not_log_out_old_child_current_device(client):
    guardian, first_token = make_family(client)
    sid = int(parse_token(first_token)['sub'])
    with SessionLocal() as db:
        old_installation = db.get(Student, sid).installation_id
    code = client.post(f'/parent/students/{sid}/rebind-code', headers=h(guardian)).json()['bind_code']
    current = client.post('/auth/student/login', json={
        'bind_code': code, 'installation_id': 'current-' + str(sid),
    }).json()['token']
    destination, destination_token = make_family(client)
    target_id = int(parse_token(destination_token)['sub'])
    code = client.post(f'/parent/students/{target_id}/rebind-code', headers=h(destination)).json()['bind_code']
    result = client.post('/auth/student/login', json={'bind_code': code, 'installation_id': old_installation})
    assert result.status_code == 200, result.text
    assert client.get('/chat/sessions', headers=h(current)).status_code == 200
    assert client.get('/chat/sessions', headers=h(first_token)).status_code == 401


def test_transfer_rolls_back_if_final_write_fails(client, monkeypatch):
    from fastapi import HTTPException
    from app.services import analytics

    guardian, old_token = make_family(client)
    destination, target_token = make_family(client)
    old_id = int(parse_token(old_token)['sub'])
    target_id = int(parse_token(target_token)['sub'])
    code = client.post(f'/parent/students/{target_id}/rebind-code', headers=h(destination)).json()['bind_code']
    with SessionLocal() as db:
        installation = db.get(Student, old_id).installation_id
    def fail(*args, **kwargs):
        raise HTTPException(503, 'injected transaction failure')
    monkeypatch.setattr(analytics, 'record', fail)
    assert client.post('/auth/student/login', json={'bind_code': code, 'installation_id': installation}).status_code == 503
    assert client.get('/chat/sessions', headers=h(old_token)).status_code == 200
    assert client.get('/chat/sessions', headers=h(target_token)).status_code == 200
    with SessionLocal() as db:
        assert db.get(Student, old_id).installation_id == installation
        assert db.query(StudentDevice).filter_by(installation_id=installation).one().student_id == old_id
        assert db.query(BindCode).filter_by(code=code).one().used_by_student_id is None
