import 'dart:convert';
import 'dart:io';

import 'package:app_core/app_core.dart';
import 'package:app_student/screens/bind_screen.dart';
import 'package:app_student/student_app.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

Future<void> settleIo(WidgetTester tester) async {
  // A real student token activates private draft I/O as well as mocked HTTP.
  for (var i = 0; i < 5; i++) {
    await tester.pump(const Duration(milliseconds: 20));
    await tester.runAsync(
      () => Future<void>.delayed(const Duration(milliseconds: 20)),
    );
  }
  await tester.pumpAndSettle();
}

void main() {
  late Directory directory;
  tearDownAll(() async => directory.delete(recursive: true));
  setUpAll(() async {
    SharedPreferences.setMockInitialValues({'app_language': 'zh-Hans'});
    await AppLanguage.I.load();
    directory = await Directory.systemTemp.createTemp(
      'heartbeat-session-test-',
    );
  });
  testWidgets('两个渠道的心跳发现孩子已删除后清除登录并回绑定页', (tester) async {
    for (final channel in ['wechat', 'googleplay']) {
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        const MethodChannel('plugins.flutter.io/path_provider'),
        (call) async => directory.path,
      );
      Api.I.channel = channel;
      addTearDown(() {
        Api.I.clearToken();
        Api.I.channel = '';
      });
      final key = channel == 'googleplay' ? 'google_login_token' : 'token';
      final claims = base64Url.encode(
        utf8.encode(
          jsonEncode({
            'role': 'student',
            'family_id': 11,
            'sub': '9',
            'device_id': 15,
            'ver': 1,
          }),
        ),
      );
      SharedPreferences.setMockInitialValues({key: 'header.$claims.signature'});
      await Api.I.loadToken();
      var heartbeats = 0;
      final client = MockClient((request) async {
        if (request.url.path == '/chat/heartbeat/reports') {
          heartbeats++;
          return http.Response(
            '{"detail":"student not found or inactive"}',
            401,
          );
        }
        final data = switch (request.url.path) {
          '/chat/teachers' || '/chat/sessions' => [],
          '/chat/heartbeat/protocol' => {'version': 2},
          '/chat/heartbeat/diagnostics' => {'ok': true},
          '/chat/learning' => {
            'today': {'refresh_after_seconds': 86400},
          },
          _ => <String, dynamic>{},
        };
        return http.Response(jsonEncode(data), 200);
      });
      addTearDown(client.close);
      await http.runWithClient(() async {
        await tester.pumpWidget(const StudentApp());
        await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 100)),
        );
        await settleIo(tester);
        expect(Api.I.hasToken, true);
        await tester.pump(const Duration(seconds: 60));
        await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 100)),
        );
        await settleIo(tester);
        expect(heartbeats, 1);
        expect(Api.I.hasToken, false);
        expect((await SharedPreferences.getInstance()).getString(key), isNull);
        expect(find.text('登录已失效'), findsOneWidget);
        await tester.tap(find.widgetWithText(FilledButton, '重新绑定'));
        await settleIo(tester);
        expect(find.byType(BindScreen), findsOneWidget);
        expect(tester.takeException(), isNull);
        await tester.pumpWidget(const SizedBox.shrink());
        await settleIo(tester);
      }, () => client);
      Api.I.clearToken();
    }
  });
}
