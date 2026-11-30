import 'dart:async';
import 'dart:convert';
import 'dart:math';
import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

class HeartbeatUploadFailure implements Exception {
  HeartbeatUploadFailure(this.status);
  final int status;
}

/// Durable reports belong to one authenticated student/device session, never a new login.
class HeartbeatOutbox {
  HeartbeatOutbox({
    required String owner,
    required this.send,
    required this.sendDiagnostics,
    required this.isCurrent,
    DateTime Function()? now,
  }) : key = 'heartbeat_outbox_v1:${base64Url.encode(utf8.encode(owner))}',
       now = now ?? DateTime.now;

  final String key;
  final Future<void> Function(Map<String, dynamic>) send;
  final Future<void> Function(List<Map<String, dynamic>>) sendDiagnostics;
  final bool Function() isCurrent;
  final DateTime Function() now;
  final _random = Random.secure();
  List<Map<String, dynamic>> _reports = [], _events = [];
  Future<void> _writes = Future.value();
  Future<void>? _sending;
  Timer? _retry;
  bool _loaded = false, _closed = false;
  SharedPreferences? _prefs;

  String _id() => List.generate(
    16,
    (_) => _random.nextInt(256).toRadixString(16).padLeft(2, '0'),
  ).join();
  int get _seconds => _reports.fold(0, (sum, r) => sum + (r['seconds'] as int));
  String _encode() => jsonEncode({'reports': _reports, 'events': _events});
  void _decode(String raw) {
    final data = jsonDecode(raw) as Map;
    _reports = (data['reports'] as List)
        .map((e) => Map<String, dynamic>.from(e as Map))
        .toList();
    _events = (data['events'] as List)
        .map((e) => Map<String, dynamic>.from(e as Map))
        .toList();
    for (final r in _reports) {
      if (!_validId(r['report_id']) ||
          !_validTime(r['ended_at']) ||
          r['seconds'] is! int ||
          (r['seconds'] as int) < 1 ||
          (r['seconds'] as int) > 120 ||
          r['attempts'] is! int ||
          (r['attempts'] as int) < 0 ||
          !{'chat', 'video'}.contains(r['source'])) {
        throw const FormatException('Invalid heartbeat report');
      }
    }
    for (final e in _events) {
      if (!_validId(e['id']) ||
          !_validTime(e['at']) ||
          !{
            'start',
            'stop',
            'queued',
            'send',
            'ack',
            'retry',
            'rejected',
            'restored',
            'expired',
            'storage_error',
          }.contains(e['event']) ||
          !{'chat', 'video', 'queue'}.contains(e['source']) ||
          e['pending_seconds'] is! int ||
          (e['pending_seconds'] as int) < 0 ||
          (e['pending_seconds'] as int) > 691200 ||
          (e['report_id'] != null && !_validId(e['report_id'])) ||
          (e['status'] != null &&
              (e['status'] is! int ||
                  (e['status'] as int) < 100 ||
                  (e['status'] as int) > 599))) {
        throw const FormatException('Invalid heartbeat diagnostic');
      }
    }
  }

  bool _validId(Object? value) =>
      value is String && RegExp(r'^[0-9a-f]{32}$').hasMatch(value);
  bool _validTime(Object? value) =>
      value is String && DateTime.tryParse(value)?.isUtc == true;

  Future<T> _edit<T>(T Function() action) {
    final result = _writes.then((_) async {
      _prefs ??= await SharedPreferences.getInstance();
      if (!_loaded) {
        final raw = _prefs!.getString(key);
        if (raw != null) {
          try {
            _decode(raw);
          } catch (error) {
            if (error is! FormatException && error is! TypeError) rethrow;
            if (!await _prefs!.setString('$key.corrupt', raw)) rethrow;
            _reports = [];
            _events = [];
            _event('storage_error');
          }
        }
        _loaded = true;
        if (_reports.isNotEmpty) _event('restored');
      }
      final before = _encode();
      try {
        final value = action();
        if (!await _prefs!.setString(key, _encode())) {
          throw StateError('Heartbeat storage unavailable');
        }
        return value;
      } catch (_) {
        _decode(before);
        debugPrint('heartbeat storage_error');
        rethrow;
      }
    });
    _writes = result.then<void>((_) {}, onError: (Object _) {});
    return result;
  }

  void _event(
    String event, {
    String? reportId,
    int? status,
    String source = 'queue',
  }) {
    _events.add({
      'id': _id(),
      'event': event,
      'at': now().toUtc().toIso8601String(),
      'pending_seconds': min(_seconds, 691200),
      'source': source,
      if (reportId != null) 'report_id': reportId,
      if (status != null) 'status': status,
    });
    if (_events.length > 100) _events.removeAt(0);
    debugPrint(
      'heartbeat $event pending_seconds=$_seconds${reportId == null ? '' : ' report_id=$reportId'}${status == null ? '' : ' status=$status'}',
    );
  }

  Future<void> diagnostic(String event, {String source = 'chat'}) async {
    if (_closed || !isCurrent()) return;
    await _edit(() => _event(event, source: source));
  }

  /// Completion means persisted locally. Only an acknowledged receipt removes a report.
  Future<void> add(
    int seconds,
    DateTime endedAt, {
    String source = 'chat',
  }) async {
    if (seconds < 1 || seconds > 120) {
      throw ArgumentError.value(seconds, 'seconds');
    }
    if (_closed || !isCurrent()) throw StateError('Heartbeat session changed');
    await _edit(() {
      final id = _id();
      _reports.add({
        'report_id': id,
        'seconds': seconds,
        'ended_at': endedAt.toUtc().toIso8601String(),
        'attempts': 0,
        'source': source,
      });
      _event('queued', reportId: id, source: source);
    });
    _run();
  }

  Future<int> pendingSeconds() => _edit(() => _seconds);

  Future<void> flush() {
    if (_closed || !isCurrent()) return Future.value();
    return _sending ??= _drain().whenComplete(() => _sending = null);
  }

  void _run() {
    unawaited(
      flush().catchError((Object _) {
        debugPrint('heartbeat storage_error');
        _schedule();
      }),
    );
  }

  void _schedule() {
    if (!_closed && isCurrent()) {
      _retry?.cancel();
      _retry = Timer(const Duration(seconds: 60), _run);
    }
  }

  Future<void> _drain() async {
    _retry?.cancel();
    // Bound catch-up traffic so offline replay cannot starve normal chat requests.
    for (var count = 0; count < 4 && !_closed && isCurrent(); count++) {
      final report = await _edit<Map<String, dynamic>?>(() {
        if (_reports.isEmpty) return null;
        final first = _reports.first;
        first['attempts'] = (first['attempts'] as int) + 1;
        _event(
          'send',
          reportId: first['report_id'] as String,
          source: first['source'] as String,
        );
        return Map<String, dynamic>.from(first);
      });
      if (report == null) break;
      final id = report['report_id'] as String;
      try {
        if (_closed || !isCurrent()) break;
        await send({
          for (final field in ['report_id', 'seconds', 'ended_at'])
            field: report[field],
        }).timeout(const Duration(seconds: 15));
        await _edit(() {
          _reports.removeWhere((r) => r['report_id'] == id);
          _event('ack', reportId: id);
        });
      } catch (error) {
        final status = error is HeartbeatUploadFailure ? error.status : null;
        final terminal = status == 409 || status == 410 || status == 422;
        await _edit(() {
          if (terminal) _reports.removeWhere((r) => r['report_id'] == id);
          _event(
            status == 410
                ? 'expired'
                : terminal
                ? 'rejected'
                : 'retry',
            reportId: id,
            status: status,
          );
        });
        if (!terminal) break;
      }
    }
    if (!_closed && isCurrent()) {
      final events = await _edit(
        () =>
            _events.take(20).map((e) => Map<String, dynamic>.from(e)).toList(),
      );
      if (events.isNotEmpty) {
        try {
          await sendDiagnostics(
            events.map((e) => {...e}..remove('id')).toList(),
          ).timeout(const Duration(seconds: 15));
          final ids = events.map((e) => e['id']).toSet();
          await _edit(() => _events.removeWhere((e) => ids.contains(e['id'])));
        } catch (_) {
          // Retain diagnostics too; a later successful connection uploads the failure trail.
        }
      }
      if (await _edit(() => _reports.isNotEmpty || _events.isNotEmpty)) {
        _schedule();
      }
    }
  }

  void close() {
    _closed = true;
    _retry?.cancel();
  }
}
