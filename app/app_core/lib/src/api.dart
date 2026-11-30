import 'dart:async';
import 'language.dart';
import 'registration_device.dart'
    if (dart.library.io) 'registration_device_io.dart';
import 'telemetry.dart';
import 'heartbeat_outbox.dart';
import 'display_date.dart';
import 'student_drafts.dart';
import 'package:flutter/foundation.dart';
import 'dart:convert';
import 'dart:math';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';

/// 默认连接本地开发 API；联调或生产可用 --dart-define=API_BASE 覆盖。
const apiBase = String.fromEnvironment(
  'API_BASE',
  defaultValue: 'http://127.0.0.1:8100',
);

void _assertValidApiBaseForRelease() {
  if (kReleaseMode) {
    final lower = apiBase.toLowerCase();
    if (lower.contains('127.0.0.1') || lower.contains('localhost') || lower.contains('10.0.2.2')) {
      throw StateError(
        'Release builds must specify a valid remote HTTPS API_BASE via --dart-define=API_BASE=https://...',
      );
    }
  }
}

class ApiException implements Exception {
  final int status;
  final String rawMessage;
  ApiException(this.status, this.rawMessage);
  String get message => trMessage(rawMessage);
  @override
  String toString() => message;
}

class Api {
  String channel = const String.fromEnvironment(
    'APP_CHANNEL',
    defaultValue: '',
  );

  String get appChannel => channel.isNotEmpty
      ? channel
      : defaultTargetPlatform == TargetPlatform.iOS
      ? 'appstore'
      : 'wechat';
  static final Api I = Api._();
  Api._();
  String? _token;

  /// 任意请求收到 401（token 失效或设备被重新绑定）时触发；
  /// 由界面层注册，统一跳转登录/重新绑定页（规格 4.3）。回调内部再次
  /// 收到 401 仍会触发本回调，回调方需自行防重入。
  static void Function()? onUnauthorized;

  void _fireUnauthorized() {
    final cb = onUnauthorized;
    if (cb == null) return;
    try {
      cb();
    } catch (_) {
      // 回调异常不影响请求方收到的 ApiException
    }
  }

  String get _tokenKey =>
      appChannel == 'googleplay' ? 'google_login_token' : 'token';

  Future<void> loadToken() async {
    final prefs = await SharedPreferences.getInstance();
    _token = prefs.getString(_tokenKey);
    _resumeHeartbeats();
  }

  Future<void> _saveToken(String? t) async {
    _token = t;
    final prefs = await SharedPreferences.getInstance();
    if (t == null) {
      _timeOutbox?.close();
      _timeOutbox = null;
      _timeOwner = null;
      FamilyTime.zone = null;
      await prefs.remove(_tokenKey);
      try {
        await StudentDrafts.clear();
      } catch (_) {
        /* No private storage available. */
      }
    } else {
      await prefs.setString(_tokenKey, t);
      _resumeHeartbeats();
    }
  }

  String? get studentDraftOwner {
    try {
      final claims =
          jsonDecode(
                utf8.decode(
                  base64Url.decode(base64Url.normalize(_token!.split('.')[1])),
                ),
              )
              as Map;
      if (claims['role'] != 'student') return null;
      return '${Uri.encodeComponent(apiBase)}:$appChannel:${claims['family_id']}:${claims['sub']}';
    } catch (_) {
      return null;
    }
  }

  bool get hasToken => _token != null;
  void clearToken() {
    _token = null;
    _timeOutbox?.close();
    _timeOutbox = null;
    _timeOwner = null;
  }

  AppEvent? _operation(String method, String path) => switch ('$method $path') {
    'POST /auth/guardian/google' => AppEvent.login,
    'POST /auth/guardian/password' => AppEvent.login,
    'POST /auth/student/password' => AppEvent.bindStudent,
    'POST /auth/student/login' => AppEvent.bindStudent,
    'POST /bind/code' => AppEvent.createBindCode,
    'POST /parent/billing/verify' => AppEvent.purchaseVerify,
    'POST /auth/logout' => AppEvent.logout,
    _ => null,
  };

  Future<dynamic> _sendRaw(
    String method,
    String path, {
    Map<String, dynamic>? body,
  }) async {
    final operation = _operation(method, path);
    try {
      final data = await _requestRaw(method, path, body: body);
      if (operation != null) Telemetry.event(operation);
      return data;
    } catch (error, stack) {
      final status = error is ApiException ? error.status : null;
      if (operation != null) {
        Telemetry.event(operation, result: EventResult.failure, status: status);
      }
      if (status == null || status >= 500) Telemetry.error(error, stack);
      rethrow;
    }
  }

  Future<dynamic> _requestRaw(
    String method,
    String path, {
    Map<String, dynamic>? body,
    http.Client? client,
    String? traceId,
  }) async {
    _assertValidApiBaseForRelease();
    final requestToken = _token;
    final uri = Uri.parse('$apiBase$path');
    final headers = {
      'Content-Type': 'application/json',
      'Accept-Language': AppLanguage.I.tag,
      'X-App-Channel': appChannel,
      if (requestToken != null) 'Authorization': 'Bearer $requestToken',
      if (traceId != null) 'X-Trace-ID': traceId,
    };
    final request = http.Request(method, uri)..headers.addAll(headers);
    if (body != null) request.body = jsonEncode(body);
    final resp = client != null
        ? await http.Response.fromStream(await client.send(request))
        : switch (method) {
            'POST' => await http.post(
              uri,
              headers: headers,
              body: jsonEncode(body ?? {}),
            ),
            'PUT' => await http.put(
              uri,
              headers: headers,
              body: jsonEncode(body ?? {}),
            ),
            'PATCH' => await http.patch(
              uri,
              headers: headers,
              body: jsonEncode(body ?? {}),
            ),
            'DELETE' => await http.delete(uri, headers: headers),
            _ => await http.get(uri, headers: headers),
          };
    final data = jsonDecode(utf8.decode(resp.bodyBytes));
    if (resp.statusCode >= 400) {
      if (resp.statusCode == 401 &&
          _token == requestToken &&
          !path.endsWith('/password')) {
        _token = null; // 会话已失效，立即清除避免界面误判已登录
        _fireUnauthorized();
      }
      throw ApiException(
        resp.statusCode,
        (data['detail'] ?? tr("请求失败")).toString(),
      );
    }
    return data;
  }

  Future<Map<String, dynamic>> _send(
    String method,
    String path, {
    Map<String, dynamic>? body,
  }) async =>
      (await _sendRaw(method, path, body: body)) as Map<String, dynamic>;

  Future<Map<String, dynamic>> learningFeedback(int messageId, String action) =>
      _send(
        'POST',
        '/chat/messages/$messageId/learning-feedback',
        body: {'action': action},
      );
  Future<Map<String, dynamic>> learningSelections() =>
      _send('GET', '/chat/learning-feedback');
  Future<Map<String, dynamic>> learningSummary({int? studentId}) => _send(
    'GET',
    studentId == null
        ? '/chat/learning'
        : '/parent/students/$studentId/learning',
  );
  Future<Map<String, dynamic>> proposeReward(
    int studentId,
    String reward,
    int stars,
    String fulfillment,
    String requestId,
  ) => _send(
    'POST',
    '/parent/students/$studentId/reward-agreements',
    body: {
      'reward': reward,
      'stars': stars,
      'fulfillment': fulfillment,
      'request_id': requestId,
    },
  );
  Future<Map<String, dynamic>> acceptReward(int agreementId) =>
      _send('POST', '/chat/reward-agreements/$agreementId/accept');
  Future<Map<String, dynamic>> redeemStars(
    int? studentId,
    int agreementId,
    String requestId,
  ) => _send(
    'POST',
    studentId == null
        ? '/chat/redemptions'
        : '/parent/students/$studentId/redemptions',
    body: {'agreement_id': agreementId, 'request_id': requestId},
  );
  Future<Map<String, dynamic>> fulfillReward(int studentId, int redemptionId) =>
      _send(
        'POST',
        '/parent/students/$studentId/redemptions/$redemptionId/fulfill',
      );

  Future<Map<String, String>> _registrationDevice() async => {
    ...await registrationHardware(),
    'platform': kIsWeb ? 'web' : defaultTargetPlatform.name,
    'os_version': registrationOsVersion(),
    'installation_id': await installationId(),
  };

  Future<String> registerGuardian(
    String phone,
    String smsCode,
    String nickname,
  ) async {
    final data = await _send(
      'POST',
      '/auth/guardian/register',
      body: {
        'phone': phone,
        'sms_code': smsCode,
        'nickname': nickname,
        'registration_device': await _registrationDevice(),
      },
    );
    await _saveToken(data['token'] as String);
    return data['role'] as String;
  }

  Future<void> passwordLogin(
    String username,
    String password, {
    bool student = false,
  }) async {
    final data = await _send(
      'POST',
      student ? '/auth/student/password' : '/auth/guardian/password',
      body: {
        'username': username,
        'password': password,
        if (student) 'installation_id': await installationId(),
      },
    );
    await _saveToken(data['token'] as String);
  }

  Future<void> guardianGoogle(String idToken) async {
    final data = await _send(
      'POST',
      '/auth/guardian/google',
      body: {
        'id_token': idToken,
        'registration_device': await _registrationDevice(),
      },
    );
    await _saveToken(data['token'] as String);
  }

  Future<void> sendGuardianSms(String phone) async {
    await _send('POST', '/auth/guardian/sms/send', body: {'phone': phone});
  }

  Future<void> guardianOneTap(
    String accessToken, {
    String nickname = '家长',
  }) async {
    final data = await _send(
      'POST',
      '/auth/guardian/one-tap',
      body: {
        'access_token': accessToken,
        'nickname': nickname,
        'registration_device': await _registrationDevice(),
      },
    );
    await _saveToken(data['token'] as String);
  }

  Future<String> studentLogin(
    String bindCode,
    String installationId,
    String nickname,
  ) async {
    final data = await _send(
      'POST',
      '/auth/student/login',
      body: {
        'bind_code': bindCode,
        'installation_id': installationId,
        'device_id': installationId,
        'nickname': nickname,
      },
    );
    await _saveToken(data['token'] as String);
    return data['role'] as String;
  }

  Future<Map<String, dynamic>> familyOverview() async {
    final data = await _send('GET', '/parent/family');
    FamilyTime.configure(data);
    return data;
  }

  Future<void> updateFamilyTimezone(String zone) async {
    await _send('PUT', '/parent/timezone', body: {'timezone': zone});
    FamilyTime.zone = zone;
  }

  Future<Map<String, dynamic>> updateStudentLearningSettings(
    int studentId,
    Map<String, dynamic> values,
  ) => _send(
    'PUT',
    '/parent/students/$studentId/learning-settings',
    body: values,
  );
  Future<Map<String, dynamic>> exportStudent(int studentId) =>
      _send('GET', '/parent/students/$studentId/export');
  Future<String> waffoManagementUrl() async =>
      (await _send('GET', '/parent/waffo/manage'))['url'] as String;

  Future<Map<String, dynamic>> students() => _send('GET', '/parent/students');

  Future<Map<String, dynamic>> createStudent(
    String nickname, {
    String gradeBand = '8-12',
    String fenceLevel = 'strict',
    List<String> forbiddenWords = const [],
  }) => _send(
    'POST',
    '/parent/students',
    body: {
      'nickname': nickname,
      'grade_band': gradeBand,
      'fence_level': fenceLevel,
      'forbidden_words': forbiddenWords,
    },
  );
  Future<void> updateStudentFenceSettings(
    int studentId, {
    required String fenceLevel,
    required List<String> forbiddenWords,
  }) => _send(
    'PUT',
    '/parent/students/$studentId/fence-settings',
    body: {'fence_level': fenceLevel, 'forbidden_words': forbiddenWords},
  );
  Future<Map<String, dynamic>> createBindCode({
    String purpose = 'new_student',
    int? targetStudentId,
  }) => _send(
    'POST',
    '/bind/code',
    body: {
      'purpose': purpose,
      if (targetStudentId != null) 'target_student_id': targetStudentId,
    },
  );

  Future<Map<String, dynamic>> rebindCode(int studentId) =>
      createBindCode(purpose: 'rebind', targetStudentId: studentId);
  Future<Map<String, dynamic>> deleteStudent(int studentId) =>
      _send('DELETE', '/parent/students/$studentId');
  Future<List<dynamic>> studentDevices(int studentId) async =>
      (await _sendRaw('GET', '/parent/students/$studentId/devices'))
          as List<dynamic>;
  Future<void> revokeStudentDevice(int studentId, int deviceId) =>
      _send('POST', '/parent/students/$studentId/devices/$deviceId/revoke');
  Future<List<dynamic>> conversations(int studentId, {String? status}) async {
    final suffix = status == null
        ? ''
        : '?status=${Uri.encodeQueryComponent(status)}';
    return (await _sendRaw(
          'GET',
          '/parent/students/$studentId/conversations$suffix',
        ))
        as List<dynamic>;
  }

  Future<List<dynamic>> messages(int conversationId) async =>
      (await _sendRaw('GET', '/parent/conversations/$conversationId/messages'))
          as List<dynamic>;
  Future<List<dynamic>> fenceEvents(int conversationId) async =>
      (await _sendRaw(
            'GET',
            '/parent/conversations/$conversationId/fence-events',
          ))
          as List<dynamic>;
  Future<Map<String, dynamic>> submitFenceFeedback(
    int conversationId, {
    int? messageId,
    int? eventId,
    String note = '',
  }) => _send(
    'POST',
    '/parent/conversations/$conversationId/feedback',
    body: {
      if (messageId != null) 'message_id': messageId,
      if (eventId != null) 'event_id': eventId,
      if (note.trim().isNotEmpty) 'note': note.trim(),
    },
  );
  Future<void> updateSettings(
    int dailyCap,
    bool reviewEnabled, {
    bool quietEnabled = true,
    int quietStart = 22,
    int quietEnd = 6,
    int dailyMinutesCap = 60,
    bool notifyFence = true,
  }) => _send(
    'PUT',
    '/parent/settings',
    body: {
      'daily_message_cap': dailyCap,
      'review_enabled': reviewEnabled,
      'quiet_enabled': quietEnabled,
      'quiet_start': quietStart,
      'quiet_end': quietEnd,
      'daily_minutes_cap': dailyMinutesCap,
      'notify_fence': notifyFence,
    },
  );

  /// 学习摘要（家长首页）：{today:{questions,blocked,guided,study,minutes}, week:{...,active_days}}
  Future<Map<String, dynamic>> studentSummary(int studentId) =>
      _send('GET', '/parent/students/$studentId/summary');

  Future<List<dynamic>> chatHistory(int conversationId) async =>
      (await _send(
            'GET',
            '/chat/conversations?conversation_id=$conversationId',
          ))
          as List<dynamic>;

  /// 学生端恢复最近对话：{conversation_id: int|null, messages: [...]}
  Future<Map<String, dynamic>> latestConversation() =>
      _send('GET', '/chat/latest');

  /// 学生端会话列表（Codex 风格抽屉）：[{conversation_id,title,message_count,last_time}]
  Future<List<dynamic>> sessions() async =>
      (await _sendRaw('GET', '/chat/sessions')) as List<dynamic>;

  /// 加载指定会话全部消息（[{id,role,content,fence_action,created_at}]）
  Future<List<dynamic>> conversationMessages(int conversationId) async =>
      (await _sendRaw(
            'GET',
            '/chat/conversations?conversation_id=$conversationId',
          ))
          as List<dynamic>;

  /// 重命名会话（学生端抽屉长按）
  Future<void> renameSession(int conversationId, String title) =>
      _send('PATCH', '/chat/sessions/$conversationId', body: {'title': title});

  /// 删除会话（学生端抽屉长按，连同消息与围栏流水）
  Future<void> deleteSession(int conversationId) =>
      _send('DELETE', '/chat/sessions/$conversationId');

  /// 置顶/取消置顶会话
  Future<void> pinSession(int conversationId, bool pinned) => _send(
    'PUT',
    '/chat/sessions/$conversationId/pin',
    body: {'pinned': pinned},
  );

  /// 家长端用量统计：{total:{tokens_in,tokens_out}, today:{...}}
  Future<Map<String, dynamic>> studentUsage(int studentId) =>
      _send('GET', '/parent/students/$studentId/usage');

  // ---------- 学段（P2 分龄） ----------
  Future<void> setGradeBand(int studentId, String band) => _send(
    'PUT',
    '/parent/students/$studentId/grade-band',
    body: {'grade_band': band},
  );

  /// 修改当前登录监护人的名字。
  Future<void> setGuardianNickname(String nickname) => _send(
    'PUT',
    '/parent/guardian/nickname',
    body: {'nickname': nickname},
  );

  /// 修改孩子昵称（P2 遗漏补齐）
  Future<void> setStudentNickname(int studentId, String nickname) => _send(
    'PUT',
    '/parent/students/$studentId/nickname',
    body: {'nickname': nickname},
  );

  /// 孩子收藏（学习沉淀，家长可见）
  Future<List<dynamic>> studentFavorites(int studentId) async =>
      (await _sendRaw('GET', '/parent/students/$studentId/favorites'))
          as List<dynamic>;

  /// 审查内容搜索（标题+消息全文）
  Future<List<dynamic>> searchConversations(int studentId, String query) async {
    final path = Uri(
      path: '/parent/students/$studentId/search',
      queryParameters: {'q': query},
    ).toString();
    return (await _sendRaw('GET', path)) as List<dynamic>;
  }

  /// 我的学习统计（学生自己可见）：{today:{questions,blocked,minutes}, week:{...,active_days}, favorites}
  Future<Map<String, dynamic>> myStats() => _send('GET', '/chat/my-stats');

  Future<Map<String, dynamic>> chatAvailability() async {
    final data = await _send('GET', '/chat/availability');
    FamilyTime.configure(data);
    return data;
  }

  /// 端侧活跃心跳（每 60s，聊天页活跃时上报；防刷单次≤120）
  HeartbeatOutbox? _timeOutbox;
  String? _timeOwner;

  String? get heartbeatOwner {
    try {
      final claims =
          jsonDecode(
                utf8.decode(
                  base64Url.decode(base64Url.normalize(_token!.split('.')[1])),
                ),
              )
              as Map;
      if (claims['role'] != 'student' || claims['device_id'] == null) {
        return null;
      }
      return '$apiBase:$appChannel:${claims['family_id']}:${claims['sub']}:${claims['device_id']}:${claims['ver']}';
    } catch (_) {
      return null;
    }
  }

  HeartbeatOutbox? _heartbeatQueue() {
    try {
      final owner = heartbeatOwner;
      if (owner == null) return null;
      if (_timeOwner == owner) return _timeOutbox;
      _timeOutbox?.close();
      _timeOwner = owner;
      Future<void> upload(
        String path,
        Map<String, dynamic> body, {
        String? traceId,
      }) async {
        if (heartbeatOwner != owner) {
          throw StateError('Heartbeat session changed');
        }
        try {
          if (heartbeatOwner != owner) {
            throw StateError('Heartbeat session changed');
          }
          final response = await _requestRaw(
            'POST',
            path,
            body: body,
            traceId: traceId,
          );
          if (response is! Map ||
              response['ok'] != true ||
              (path == '/chat/heartbeat/reports' &&
                  response['report_id']?.toString().replaceAll('-', '') !=
                      body['report_id'])) {
            // A malformed response is not proof of a committed receipt.
            throw HeartbeatUploadFailure(503);
          }
        } on ApiException catch (e) {
          throw HeartbeatUploadFailure(e.status == 404 ? 503 : e.status);
        }
      }

      return _timeOutbox = HeartbeatOutbox(
        owner: owner,
        isCurrent: () => heartbeatOwner == owner,
        send: (body) => upload(
          '/chat/heartbeat/reports',
          body,
          traceId: body['report_id'] as String,
        ),
        sendDiagnostics: (events) =>
            upload('/chat/heartbeat/diagnostics', {'events': events}),
      );
    } catch (_) {
      return null;
    }
  }

  void _resumeHeartbeats() {
    final queue = _heartbeatQueue();
    if (queue != null) {
      unawaited(
        queue.flush().catchError((Object _) {
          debugPrint('heartbeat storage_error');
        }),
      );
    }
  }

  Future<void> heartbeat(
    int seconds, {
    DateTime? endedAt,
    String source = 'chat',
  }) async {
    final queue = _heartbeatQueue();
    if (queue == null) throw StateError('Student session required');
    await queue.add(seconds, endedAt ?? DateTime.now(), source: source);
  }

  Future<void> heartbeatDiagnostic(
    String event, {
    String source = 'chat',
  }) async {
    await _heartbeatQueue()?.diagnostic(event, source: source);
    _resumeHeartbeats();
  }

  Future<Map<String, dynamic>> searchVideos(String query, {int page = 1}) =>
      _send('GET', '/chat/videos?q=${Uri.encodeQueryComponent(query)}&page=$page');
  Future<Map<String, dynamic>> videoPlayback(String id) =>
      _send('GET', '/chat/videos/${Uri.encodeComponent(id)}');

  // ---------- 收藏（P2 学生端） ----------
  Future<Map<String, dynamic>> addFavorite(int messageId) =>
      _send('POST', '/chat/favorites', body: {'message_id': messageId});
  Future<List<dynamic>> myFavorites() async =>
      (await _sendRaw('GET', '/chat/favorites')) as List<dynamic>;
  Future<void> deleteFavorite(int id) => _send('DELETE', '/chat/favorites/$id');

  Future<Map<String, dynamic>> reportMessage(int messageId, String reason) =>
      _send(
        'POST',
        '/chat/reports',
        body: {'message_id': messageId, 'reason': reason},
      );
  Future<List<dynamic>> myReports() async =>
      (await _sendRaw('GET', '/chat/reports')) as List<dynamic>;

  // ---------- 订阅（P0） ----------
  Future<Map<String, dynamic>> subscription() =>
      _send('GET', '/parent/subscription');
  Future<Map<String, dynamic>> billingCatalog({
    required int seatCount,
    String channel = 'wechat',
  }) => _send(
    'GET',
    '/parent/billing/catalog?channel=$channel&seat_count=$seatCount',
  );
  Future<Map<String, dynamic>> billingAccount() =>
      _send('GET', '/parent/billing/account');
  Future<Map<String, dynamic>> prepareStorePurchase(
    String channel,
    String productCode,
  ) => _send(
    'POST',
    '/parent/billing/purchase',
    body: {'channel': channel, 'product_code': productCode},
  );
  Future<Map<String, dynamic>> verifyStorePurchase(
    String channel,
    String reference,
  ) => _send(
    'POST',
    '/parent/billing/verify',
    body: {'channel': channel, 'reference': reference},
  );
  Future<Map<String, dynamic>> createPaymentOrder(
    String kind,
    String key, {
    int? targetSeatCount,
  }) => _send(
    'POST',
    '/parent/payments/orders',
    body: {
      'kind': kind,
      'count': 1,
      'idempotency_key': key,
      if (targetSeatCount != null) 'target_seat_count': targetSeatCount,
    },
  );
  Future<Map<String, dynamic>> pendingPayments() =>
      _send('GET', '/parent/payments/pending');
  Future<Map<String, dynamic>> paymentOrder(int id) =>
      _send('GET', '/parent/payments/orders/$id');
  Future<Map<String, dynamic>> preparePayment(int id) =>
      _send('POST', '/parent/payments/orders/$id/prepare');
  Future<Map<String, dynamic>> confirmDemoPayment(int id) =>
      _send('POST', '/parent/payments/orders/$id/demo-confirm');
  Future<Map<String, dynamic>> closePaymentOrder(int id) =>
      _send('POST', '/parent/payments/orders/$id/close');
  Future<Map<String, dynamic>> paySubscription({String? idempotencyKey}) =>
      _send(
        'POST',
        '/parent/subscription/pay',
        body: {if (idempotencyKey != null) 'idempotency_key': idempotencyKey},
      );
  Future<Map<String, dynamic>> addSubscriptionSeats(
    int count, {
    required String idempotencyKey,
  }) => _send(
    'POST',
    '/parent/subscription/seats',
    body: {'count': count, 'idempotency_key': idempotencyKey},
  );

  // ---------- 通知中心（P0） ----------
  Future<Map<String, dynamic>> notifications({
    bool unreadOnly = false,
    int page = 1,
    int size = 30,
  }) => _send(
    'GET',
    '/parent/notifications?page=$page&size=$size&unread_only=$unreadOnly',
  );
  Future<void> readNotification(int id) =>
      _send('PUT', '/parent/notifications/$id/read');
  Future<void> readAllNotifications() =>
      _send('POST', '/parent/notifications/read-all');

  Future<String> installationId() async {
    const secure = FlutterSecureStorage();
    try {
      final existing = await secure.read(key: 'installation_id');
      if (existing != null && existing.length >= 8) return existing;
      final value = _newInstallationId();
      await secure.write(key: 'installation_id', value: value);
      return value;
    } catch (_) {
      // Test/web fallback; mobile builds use Keychain/Keystore above.
    }
    final prefs = await SharedPreferences.getInstance();
    final existing = prefs.getString('installation_id');
    if (existing != null && existing.length >= 8) return existing;
    final value = _newInstallationId();
    await prefs.setString('installation_id', value);
    return value;
  }

  String _newInstallationId() {
    final random = Random.secure();
    final bytes = List<int>.generate(16, (_) => random.nextInt(256));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    final hex = bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).join();
    return '${hex.substring(0, 8)}-${hex.substring(8, 12)}-${hex.substring(12, 16)}-${hex.substring(16, 20)}-${hex.substring(20)}';
  }

  Future<List<dynamic>> teachers() async =>
      (await _sendRaw('GET', '/chat/teachers')) as List<dynamic>;

  Future<Map<String, dynamic>> selectTeacher(int teacherId) =>
      _send('PUT', '/chat/teachers/selection', body: {'teacher_id': teacherId});

  Future<List<dynamic>> studentGrades({bool includeDeleted = false}) async {
    final suffix = includeDeleted ? '?include_deleted=true' : '';
    return (await _sendRaw('GET', '/chat/grades$suffix')) as List<dynamic>;
  }

  Future<Map<String, dynamic>> addStudentGrade(Map<String, dynamic> grade) =>
      _send('POST', '/chat/grades', body: grade);
  Future<Map<String, dynamic>> editStudentGrade(
    int gradeId,
    Map<String, dynamic> grade,
  ) => _send('PATCH', '/chat/grades/$gradeId', body: grade);
  Future<void> deleteStudentGrade(int gradeId) =>
      _send('DELETE', '/chat/grades/$gradeId');
  Future<void> restoreStudentGrade(int gradeId) =>
      _send('POST', '/chat/grades/$gradeId/restore');
  Future<List<dynamic>> studentGradeHistory(int gradeId) async =>
      (await _sendRaw('GET', '/chat/grades/$gradeId/history')) as List<dynamic>;
  Future<Map<String, dynamic>> studentGradeTrend({
    String? subject,
    String? from,
    String? to,
  }) async {
    final query = <String, String>{
      if (subject != null && subject.isNotEmpty) 'subject': subject,
      if (from != null && from.isNotEmpty) 'from': from,
      if (to != null && to.isNotEmpty) 'to': to,
    };
    final suffix = query.isEmpty
        ? ''
        : '?${query.entries.map((e) => '${Uri.encodeQueryComponent(e.key)}=${Uri.encodeQueryComponent(e.value)}').join('&')}';
    return _send('GET', '/chat/grade-trend$suffix');
  }

  Future<Map<String, dynamic>> studentAcademicAssessment({
    String? from,
    String? to,
  }) => _send(
    'POST',
    '/chat/academic-assessments',
    body: {if (from != null) 'from': from, if (to != null) 'to': to},
  );
  Future<List<dynamic>> studentAcademicAssessments() async =>
      (await _sendRaw('GET', '/chat/academic-assessments')) as List<dynamic>;

  Future<List<dynamic>> parentGrades(
    int studentId, {
    bool includeDeleted = false,
  }) async {
    final suffix = includeDeleted ? '?include_deleted=true' : '';
    return (await _sendRaw('GET', '/parent/students/$studentId/grades$suffix'))
        as List<dynamic>;
  }

  Future<Map<String, dynamic>> addParentGrade(
    int studentId,
    Map<String, dynamic> grade,
  ) => _send('POST', '/parent/students/$studentId/grades', body: grade);
  Future<Map<String, dynamic>> editParentGrade(
    int studentId,
    int gradeId,
    Map<String, dynamic> grade,
  ) => _send(
    'PATCH',
    '/parent/students/$studentId/grades/$gradeId',
    body: grade,
  );
  Future<void> deleteParentGrade(int studentId, int gradeId) =>
      _send('DELETE', '/parent/students/$studentId/grades/$gradeId');
  Future<void> restoreParentGrade(int studentId, int gradeId) =>
      _send('POST', '/parent/students/$studentId/grades/$gradeId/restore');
  Future<List<dynamic>> parentGradeHistory(int studentId, int gradeId) async =>
      (await _sendRaw(
            'GET',
            '/parent/students/$studentId/grades/$gradeId/history',
          ))
          as List<dynamic>;
  Future<Map<String, dynamic>> parentGradeTrend(
    int studentId, {
    String? subject,
    String? from,
    String? to,
  }) async {
    final query = <String, String>{
      if (subject != null && subject.isNotEmpty) 'subject': subject,
      if (from != null && from.isNotEmpty) 'from': from,
      if (to != null && to.isNotEmpty) 'to': to,
    };
    final suffix = query.isEmpty
        ? ''
        : '?${query.entries.map((e) => '${Uri.encodeQueryComponent(e.key)}=${Uri.encodeQueryComponent(e.value)}').join('&')}';
    return _send('GET', '/parent/students/$studentId/grade-trend$suffix');
  }

  Future<Map<String, dynamic>> parentAcademicAssessment(
    int studentId, {
    String? from,
    String? to,
  }) => _send(
    'POST',
    '/parent/students/$studentId/academic-assessments',
    body: {if (from != null) 'from': from, if (to != null) 'to': to},
  );
  Future<List<dynamic>> parentAcademicAssessments(int studentId) async =>
      (await _sendRaw(
            'GET',
            '/parent/students/$studentId/academic-assessments',
          ))
          as List<dynamic>;
  Future<Map<String, dynamic>> parentWellbeingAssessment(
    int studentId, {
    String? from,
    String? to,
  }) => _send(
    'POST',
    '/parent/students/$studentId/wellbeing-assessments',
    body: {if (from != null) 'from': from, if (to != null) 'to': to},
  );
  Future<List<dynamic>> parentWellbeingAssessments(int studentId) async =>
      (await _sendRaw(
            'GET',
            '/parent/students/$studentId/wellbeing-assessments',
          ))
          as List<dynamic>;
  Future<void> ackWellbeingAssessment(int assessmentId, String status) => _send(
    'POST',
    '/parent/wellbeing-assessments/$assessmentId/ack',
    body: {'status': status},
  );

  Future<void> deleteStudentAccount() async {
    await _send(
      'POST',
      '/auth/student/account/delete',
      body: {'confirmation': 'DELETE'},
    );
    await _saveToken(null);
  }

  /// 服务端确认接收删除申请后才清除本机凭证；失败时保留登录以便重试。
  Future<String> requestAccountDeletion() async {
    final result = await _send(
      'POST',
      '/parent/account/deletion-request',
      body: {'confirmation': 'DELETE'},
    );
    final requestId = result['request_id'] as String;
    await _saveToken(null);
    return requestId;
  }

  /// 退出登录：服务端吊销当前 token（版本+1），并清除本地
  Future<void> logout() async {
    try {
      await _send('POST', '/auth/logout');
    } catch (_) {
      // 服务端不可达或 token 已失效时，仍清除本机凭证。
    } finally {
      await _saveToken(null);
    }
  }

  Future<Map<String, dynamic>> mediaImage(String assetId) =>
      _send('GET', '/media/$assetId');

  Future<Map<String, dynamic>> conversationCapabilities(int id) =>
      _send('GET', '/chat/sessions/$id/capabilities');

  Future<Map<String, dynamic>> requestDiagram(int id) => _send(
    'POST',
    '/chat/messages/$id/diagram',
    body: {'locale': AppLanguage.I.tag},
  );

  Future<Map<String, dynamic>> imageJob(int id) =>
      _send('GET', '/chat/image-jobs/$id');

  Future<Map<String, dynamic>> uploadChatImage(
    Uint8List bytes, {
    int? conversationId,
    int? teacherId,
    Future<void>? cancelled,
  }) async {
    final client = http.Client();
    var isCancelled = false;
    cancelled?.then((_) {
      isCancelled = true;
      client.close();
    });
    void checkCancelled() {
      if (isCancelled) throw http.ClientException('Image upload cancelled');
    }

    try {
      final upload = await _requestRaw(
        'POST',
        '/media/uploads',
        client: client,
        body: {
          if (conversationId != null) 'conversation_id': conversationId,
          if (teacherId != null) 'teacher_id': teacherId,
        },
      );
      checkCancelled();
      if (bytes.length > (upload['max_bytes'] as int)) {
        throw ApiException(422, '图片超过大小限制，请选择较小的图片');
      }
      final request =
          http.MultipartRequest(
              'POST',
              Uri.parse(upload['upload_url'] as String),
            )
            ..fields['key'] = upload['key'] as String
            ..fields['token'] = upload['token'] as String
            ..files.add(
              http.MultipartFile.fromBytes(
                'file',
                bytes,
                filename: 'question.jpg',
              ),
            );
      final response = await client
          .send(request)
          .timeout(const Duration(seconds: 60));
      await response.stream.drain<void>().timeout(const Duration(seconds: 60));
      checkCancelled();
      if (response.statusCode != 200) throw ApiException(503, '图片上传失败，请重试');
      final block = await _requestRaw(
        'POST',
        '/media/${upload['asset_id']}/complete',
        body: {},
        client: client,
      );
      checkCancelled();
      return block;
    } finally {
      client.close();
    }
  }

  /// 发消息（非流式）：返回 assistant 消息。
  Future<Map<String, dynamic>> sendChat(
    int? conversationId,
    String content, {
    int? teacherId,
    List<String> assetIds = const [],
  }) => _send(
    'POST',
    '/chat',
    body: {
      'conversation_id': conversationId,
      'content': content,
      'asset_ids': assetIds,
      'locale': AppLanguage.I.tag,
      if (teacherId != null) 'teacher_id': teacherId,
    },
  );

  /// 流式聊天（SSE）。onDelta 逐段回调，安全复核拦截时 onReplace 替换正文；
  /// meta 事件先回调 onMeta；
  /// 返回 done 事件数据（message_id/tokens）。流内 error 事件抛 ApiException(503)。
  Future<Map<String, dynamic>> sendChatStream(
    int? conversationId,
    String content, {
    List<String> assetIds = const [],
    int? teacherId,
    int? retryMessageId,
    void Function(String text)? onDelta,
    void Function(String text)? onReplace,
    void Function(Map<String, dynamic> meta)? onMeta,
  }) async {
    final client = http.Client();
    _assertValidApiBaseForRelease();
    try {
      final req =
          http.Request(
              'POST',
              Uri.parse(
                '$apiBase/chat/stream${assetIds.isEmpty ? '?live=true' : ''}',
              ),
            )
            ..headers['Content-Type'] = 'application/json'
            ..headers['Accept-Language'] = AppLanguage.I.tag
            ..headers['X-App-Channel'] = appChannel
            ..headers['Authorization'] = 'Bearer ${_token ?? ''}'
            ..body = jsonEncode({
              'conversation_id': conversationId,
              'content': content,
              'asset_ids': assetIds,
              'locale': AppLanguage.I.tag,
              if (teacherId != null) 'teacher_id': teacherId,
              if (retryMessageId != null) 'retry_message_id': retryMessageId,
            });
      final resp = await client.send(req);
      if (resp.statusCode >= 400) {
        final reservedId = int.tryParse(
          resp.headers['x-user-message-id'] ?? '',
        );
        if (reservedId != null) {
          onMeta?.call({
            'user_message_id': reservedId,
            'conversation_id': int.tryParse(
              resp.headers['x-conversation-id'] ?? '',
            ),
          });
        }
        final body = await resp.stream.bytesToString();
        final data = jsonDecode(body);
        if (resp.statusCode == 401) {
          _token = null;
          _fireUnauthorized();
        }
        throw ApiException(
          resp.statusCode,
          (data['detail'] ?? tr("请求失败")).toString(),
        );
      }
      Map<String, dynamic>? done;
      String? event;
      String? dataBuf;
      Future<void> dispatch() async {
        if (event == null || dataBuf == null) return;
        final data = jsonDecode(dataBuf!) as Map<String, dynamic>;
        switch (event) {
          case 'meta':
            conversationIdCache = data['conversation_id'] as int?;
            onMeta?.call(data);
          case 'delta':
            onDelta?.call(data['text'] as String);
          case 'replace':
            onReplace?.call(data['text'] as String);
          case 'done':
            done = data;
          case 'error':
            throw ApiException(503, data['message'] as String? ?? tr("服务不可用"));
        }
        event = null;
        dataBuf = null;
      }

      await for (final raw
          in resp.stream
              .transform(utf8.decoder)
              .transform(const LineSplitter())) {
        if (raw.startsWith('event:')) {
          await dispatch();
          event = raw.substring(6).trim();
        } else if (raw.startsWith('data:')) {
          dataBuf = raw.substring(5).trim();
        } else if (raw.trim().isEmpty) {
          await dispatch();
        }
      }
      await dispatch();
      Telemetry.event(AppEvent.chatSend);
      return done ?? {};
    } catch (error, stack) {
      final status = error is ApiException ? error.status : null;
      Telemetry.event(
        AppEvent.chatSend,
        result: EventResult.failure,
        status: status,
      );
      if (status == null || status >= 500) Telemetry.error(error, stack);
      rethrow;
    } finally {
      client.close();
    }
  }

  int? conversationIdCache;
}
