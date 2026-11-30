import 'dart:convert';
import 'package:app_core/src/heartbeat_outbox.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));
  test('响应丢失和重启后的重试沿用原编号、时长、时间', () async {
    final sent = <Map<String, dynamic>>[];
    final ended = DateTime.utc(2026, 11, 30, 15, 59);
    var fail = true;
    HeartbeatOutbox box() => HeartbeatOutbox(
      owner: 'student-1-device-1',
      isCurrent: () => true,
      send: (body) async {
        sent.add(body);
        if (fail) throw HeartbeatUploadFailure(503);
      },
      sendDiagnostics: (_) async {},
    );
    final first = box();
    await first.add(60, ended);
    await first.flush();
    expect(await first.pendingSeconds(), 60);
    first.close();
    fail = false;
    final restored = box();
    await restored.flush();
    expect(await restored.pendingSeconds(), 0);
    expect(sent.length, 2);
    expect(sent[0], sent[1]);
    expect(sent[1]['ended_at'], ended.toIso8601String());
    restored.close();
  });
  test('追加时长不会被进行中的确认覆盖', () async {
    final sent = <int>[];
    var added = false;
    late HeartbeatOutbox box;
    box = HeartbeatOutbox(
      owner: 'student',
      isCurrent: () => true,
      send: (body) async {
        sent.add(body['seconds'] as int);
        if (!added) {
          added = true;
          await box.add(15, DateTime.now(), source: 'video');
        }
      },
      sendDiagnostics: (_) async {},
    );
    await box.add(60, DateTime.now());
    await box.flush();
    expect(sent, [60, 15]);
    expect(await box.pendingSeconds(), 0);
    box.close();
  });
  for (final status in [401, 429, 500]) {
    test('$status 保留待上传报告和失败诊断', () async {
      final diagnostics = <Map<String, dynamic>>[];
      final box = HeartbeatOutbox(
        owner: 'student',
        isCurrent: () => true,
        send: (_) async => throw HeartbeatUploadFailure(status),
        sendDiagnostics: (events) async {
          diagnostics.addAll(events);
        },
      );
      await box.add(30, DateTime.now());
      await box.flush();
      expect(await box.pendingSeconds(), 30);
      expect(
        diagnostics.any((e) => e['event'] == 'retry' && e['status'] == status),
        isTrue,
      );
      box.close();
    });
  }
  test('两个孩子设备的队列隔离，旧会话不再发送', () async {
    var current = true;
    var sends = 0;
    final old = HeartbeatOutbox(
      owner: 'student-1-device-1',
      isCurrent: () => current,
      send: (_) async => throw HeartbeatUploadFailure(503),
      sendDiagnostics: (_) async {},
    );
    await old.add(60, DateTime.now());
    await old.flush();
    current = false;
    await old.flush();
    final next = HeartbeatOutbox(
      owner: 'student-2-device-2',
      isCurrent: () => true,
      send: (_) async {
        sends++;
      },
      sendDiagnostics: (_) async {},
    );
    await next.flush();
    expect(await next.pendingSeconds(), 0);
    expect(sends, 0);
    old.close();
    next.close();
  });
  test('超期报告不再重试，原因进入诊断', () async {
    final diagnostics = <Map<String, dynamic>>[];
    final box = HeartbeatOutbox(
      owner: 'student',
      isCurrent: () => true,
      send: (_) async => throw HeartbeatUploadFailure(410),
      sendDiagnostics: (events) async {
        diagnostics.addAll(events);
      },
    );
    await box.add(30, DateTime.now());
    await box.flush();
    expect(await box.pendingSeconds(), 0);
    expect(diagnostics.any((e) => e['event'] == 'expired'), isTrue);
    expect(jsonEncode(diagnostics), isNot(contains('Authorization')));
    box.close();
  });
  for (final raw in [
    'corrupt-json',
    '{"reports":[{"bad":"data"}],"events":[]}',
  ]) {
    test('损坏队列保留副本并恢复后续上报：$raw', () async {
      final sent = <Map<String, dynamic>>[];
      final events = <Map<String, dynamic>>[];
      final box = HeartbeatOutbox(
        owner: 'student',
        isCurrent: () => true,
        send: (body) async {
          sent.add(body);
        },
        sendDiagnostics: (batch) async {
          events.addAll(batch);
        },
      );
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(box.key, raw);
      await box.add(30, DateTime.now());
      await box.flush();
      expect(sent.single['seconds'], 30);
      expect(prefs.getString('${box.key}.corrupt'), raw);
      expect(events.any((e) => e['event'] == 'storage_error'), isTrue);
      box.close();
    });
  }
}
