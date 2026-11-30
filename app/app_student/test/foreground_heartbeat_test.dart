import 'package:app_student/foreground_heartbeat.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  testWidgets('后台时间不累计，前台零散秒数会结算', (tester) async {
    final reports = <int>[];
    final heartbeat = ForegroundHeartbeat((seconds, _) async {
      reports.add(seconds);
    });
    heartbeat.start();
    await tester.pump(const Duration(seconds: 30));
    heartbeat.stop();
    await tester.pump();
    expect(reports, [30]);
    await tester.pump(const Duration(seconds: 90));
    expect(reports, [30]);
    heartbeat.start();
    await tester.pump(const Duration(seconds: 60));
    expect(reports, [30, 60]);
    heartbeat.stop();
  });

  testWidgets('入队失败保留原时长和日期，恢复后只提交一次', (tester) async {
    var failed = true;
    var now = DateTime.utc(2026, 11, 30, 15, 59, 50);
    final reports = <(int, DateTime)>[];
    final heartbeat = ForegroundHeartbeat((seconds, endedAt) async {
      if (failed) throw StateError('storage failed');
      reports.add((seconds, endedAt));
    }, now: () => now);
    heartbeat.start();
    await tester.pump(const Duration(seconds: 20));
    heartbeat.stop();
    await tester.pump();
    expect(reports, isEmpty);
    failed = false;
    now = now.add(const Duration(hours: 1));
    heartbeat.start();
    await tester.pump();
    expect(reports.single, (20, DateTime.utc(2026, 11, 30, 15, 59, 50)));
    heartbeat.stop();
    await tester.pump();
    expect(reports.length, 1);
  });

  testWidgets('会话更换后不把旧页面时长发送给新孩子', (tester) async {
    var current = true;
    final reports = <int>[];
    final heartbeat = ForegroundHeartbeat((seconds, _) async {
      reports.add(seconds);
    }, isCurrent: () => current);
    heartbeat.start();
    await tester.pump(const Duration(seconds: 30));
    current = false;
    heartbeat.stop();
    await tester.pump();
    expect(reports, isEmpty);
  });
}
