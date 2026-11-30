import 'dart:async';
import 'dart:collection';
import 'package:flutter/foundation.dart';

/// Only foreground seconds count. A failed local enqueue retains its original timestamp.
class ForegroundHeartbeat {
  ForegroundHeartbeat(
    this.report, {
    DateTime Function()? now,
    bool Function()? isCurrent,
    this.intervalSeconds = 60,
  }) : now = now ?? DateTime.now,
       isCurrent = isCurrent ?? (() => true);

  final Future<void> Function(int seconds, DateTime endedAt) report;
  final DateTime Function() now;
  final bool Function() isCurrent;
  final int intervalSeconds;
  final _pending = Queue<(int, DateTime)>();
  Timer? _timer;
  int _seconds = 0;
  bool _sending = false;

  void start() {
    unawaited(_drain());
    _timer ??= Timer.periodic(const Duration(seconds: 1), (_) {
      _seconds++;
      if (_seconds >= intervalSeconds) _flush();
    });
  }

  void stop() {
    _timer?.cancel();
    _timer = null;
    _flush();
  }

  void _flush() {
    if (_seconds > 0) {
      _pending.add((_seconds, now().toUtc()));
      _seconds = 0;
    }
    unawaited(_drain());
  }

  Future<void> _drain() async {
    if (_sending) return;
    _sending = true;
    try {
      while (_pending.isNotEmpty && isCurrent()) {
        final (seconds, endedAt) = _pending.first;
        await report(seconds, endedAt);
        _pending.removeFirst();
      }
    } catch (_) {
      // This is a local persistence failure; network failures stay in the durable outbox.
      debugPrint('heartbeat storage_error');
    } finally {
      _sending = false;
    }
  }
}
