import 'dart:async';
import 'dart:convert';
import 'package:app_core/app_core.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  tearDown(() {
    Api.I.clearToken();
    Api.I.channel = '';
  });
  Future<void> login() async {
    final claims = base64Url.encode(
      utf8.encode(
        jsonEncode({
          'role': 'student',
          'family_id': 1,
          'sub': '2',
          'device_id': 3,
          'ver': 1,
        }),
      ),
    );
    SharedPreferences.setMockInitialValues({
      'token': 'header.$claims.signature',
    });
    Api.I.channel = 'wechat';
    await Api.I.loadToken();
    await Future<void>.delayed(Duration.zero);
  }

  test('真实API路径重试沿用编号，渠道和请求追踪头可关联', () async {
    final reports = <Map<String, dynamic>>[];
    var diagnostic = Completer<void>();
    final client = MockClient((request) async {
      if (request.url.path == '/chat/heartbeat/reports') {
        final body = jsonDecode(request.body) as Map<String, dynamic>;
        reports.add(body);
        expect(request.headers['X-App-Channel'], 'wechat');
        expect(request.headers['X-Trace-ID'], body['report_id']);
        return reports.length == 1
            ? http.Response('{"detail":"unavailable"}', 503)
            : http.Response(
                jsonEncode({'ok': true, 'report_id': body['report_id']}),
                200,
              );
      }
      if (!diagnostic.isCompleted) diagnostic.complete();
      return http.Response('{"ok":true}', 200);
    });
    await http.runWithClient(() async {
      await login();
      await Api.I.heartbeat(60, endedAt: DateTime.utc(2026, 11, 30, 12));
      await diagnostic.future.timeout(const Duration(seconds: 2));
      await Future<void>.delayed(Duration.zero);
      diagnostic = Completer<void>();
      await Api.I.heartbeatDiagnostic('start');
      await diagnostic.future.timeout(const Duration(seconds: 2));
      await Future<void>.delayed(Duration.zero);
      expect(reports.length, 2);
      expect(reports[0], reports[1]);
    }, () => client);
    client.close();
  });
  test('旧服务404保留报告，不向不支持去重的旧接口发送', () async {
    final posted = Completer<void>();
    final paths = <String>[];
    final client = MockClient((request) async {
      paths.add(request.url.path);
      if (request.url.path == '/chat/heartbeat/reports' &&
          !posted.isCompleted) {
        posted.complete();
      }
      return http.Response('{"detail":"Not Found"}', 404);
    });
    await http.runWithClient(() async {
      await login();
      await Api.I.heartbeat(60);
      await posted.future.timeout(const Duration(seconds: 2));
      await Future<void>.delayed(Duration.zero);
      final prefs = await SharedPreferences.getInstance();
      final stored = prefs
          .getKeys()
          .where((k) => k.startsWith('heartbeat_outbox_v1:'))
          .single;
      final data = jsonDecode(prefs.getString(stored)!) as Map;
      expect((data['reports'] as List).single['seconds'], 60);
      expect(paths, isNot(contains('/chat/heartbeat')));
    }, () => client);
    client.close();
  });
  test('无效确认保留报告，不把普通200当作成功回执', () async {
    final received = Completer<void>();
    final client = MockClient((request) async {
      if (request.url.path.endsWith('/reports')) {
        return http.Response('{"ok":true,"report_id":"unrelated"}', 200);
      }
      if (!received.isCompleted) received.complete();
      return http.Response('{"ok":true}', 200);
    });
    await http.runWithClient(() async {
      await login();
      await Api.I.heartbeat(60);
      await received.future.timeout(const Duration(seconds: 2));
      await Future<void>.delayed(Duration.zero);
      final prefs = await SharedPreferences.getInstance();
      final key = prefs
          .getKeys()
          .where((k) => k.startsWith('heartbeat_outbox_v1:'))
          .single;
      expect(
        (jsonDecode(prefs.getString(key)!)['reports'] as List)
            .single['seconds'],
        60,
      );
    }, () => client);
    client.close();
  });

  test('换绑后的新登录不被旧请求迟到的401清除', () async {
    final response = Completer<http.Response>();
    var unauthorized = 0;
    Api.onUnauthorized = () {
      unauthorized++;
    };
    addTearDown(() => Api.onUnauthorized = null);
    final client = MockClient((request) => response.future);
    await http.runWithClient(() async {
      await login();
      final pending = expectLater(
        Api.I.chatAvailability(),
        throwsA(isA<ApiException>()),
      );
      final claims = base64Url.encode(
        utf8.encode(
          jsonEncode({
            'role': 'student',
            'family_id': 4,
            'sub': '5',
            'device_id': 6,
            'ver': 1,
          }),
        ),
      );
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString('token', 'header.$claims.signature');
      await Api.I.loadToken();
      response.complete(http.Response('{"detail":"expired"}', 401));
      await pending;
      expect(Api.I.hasToken, isTrue);
      expect(unauthorized, 0);
    }, () => client);
    client.close();
  });
}
