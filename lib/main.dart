import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;

const _kChromeUA =
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/120.0.0.0 Safari/537.36';

/// Backend base URL. Override at build/run time with:
///   flutter run --dart-define=BACKEND_URL=http://192.168.1.10:8000
const _kBackendBase = String.fromEnvironment('BACKEND_URL', defaultValue: 'http://127.0.0.1:8000');

void main() {
  runApp(const ShopeeApp());
}

class ShopeeApp extends StatelessWidget {
  const ShopeeApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Shopee',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: Colors.orange),
        useMaterial3: true,
      ),
      home: const HomePage(),
    );
  }
}

class _ShopItem {
  final String name;
  final double price;
  final String imageUrl;
  final int sold;
  final String location;
  final double rating;
  final int itemid;
  final int shopid;

  const _ShopItem({
    required this.name,
    required this.price,
    required this.imageUrl,
    required this.sold,
    required this.location,
    required this.rating,
    required this.itemid,
    required this.shopid,
  });

  String get url => 'https://shopee.co.id/product/$shopid/$itemid';
}

class _SortOption {
  final String label;
  final String key;

  const _SortOption(this.label, this.key);
}

const _sortOptions = <_SortOption>[
  _SortOption('Termurah', 'price_asc'),
  _SortOption('Termahal', 'price_desc'),
  _SortOption('Terlaris', 'sales'),
  _SortOption('Terbaru', 'ctime'),
  _SortOption('Relevansi', 'relevancy'),
];

class _FlashItem {
  final String name;
  final double price;
  final double originalPrice;
  final int discount;
  final String imageUrl;
  final int sold;
  final int stock;
  final String location;
  final double rating;
  final int itemid;
  final int shopid;

  const _FlashItem({
    required this.name,
    required this.price,
    required this.originalPrice,
    required this.discount,
    required this.imageUrl,
    required this.sold,
    required this.stock,
    required this.location,
    required this.rating,
    required this.itemid,
    required this.shopid,
  });

  String get url => 'https://shopee.co.id/product/$shopid/$itemid';
}

class HomePage extends StatefulWidget {
  const HomePage({super.key});

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  final TextEditingController _cookieController = TextEditingController();
  final TextEditingController _urlController = TextEditingController();
  final TextEditingController _selVarianController = TextEditingController();
  final TextEditingController _searchKeywordController = TextEditingController();
  final TextEditingController _maxPriceController = TextEditingController();
  final FocusNode _maxPriceFocus = FocusNode();

  String? _username;
  String? _loginInfo;
  String? _productResult;
  String? _buyInfo;
  bool _loggingIn = false;
  bool _resettingProfile = false;
  String? _resetInfo;
  bool _checkingProduct = false;
  bool _buying = false;
  bool _headful = false;

  bool _searching = false;
  String? _searchError;
  List<_ShopItem> _searchResults = const [];
  int _sortIndex = 0;

  bool _flashLoading = false;
  String? _flashError;
  String? _flashSessionInfo;
  List<_FlashItem> _flashItems = const [];
  List<_FlashItem> _cheapestItems = const [];
  bool _cheapestView = false;

  List<Map<String, dynamic>> _hotItems = [];
  bool _monitorLoading = false;
  String? _monitorInfo;
  Timer? _monitorTimer;
  Map<String, dynamic> _checkoutStatus = const {};
  bool _monitorEnabled = false;
  bool _autoCheckoutEnabled = false;
  bool _savingSettings = false;

  String _cookies = '';

  final List<String> _logs = [];

  @override
  void initState() {
    super.initState();
    _monitorTimer =
        Timer.periodic(const Duration(seconds: 5), (_) => _loadMonitor());
  }

  @override
  void dispose() {
    _monitorTimer?.cancel();
    _cookieController.dispose();
    _urlController.dispose();
    _selVarianController.dispose();
    _searchKeywordController.dispose();
    _maxPriceController.dispose();
    _maxPriceFocus.dispose();
    super.dispose();
  }

  void _term(String line) {
    if (!mounted) return;
    final t = DateTime.now();
    final ts = '${t.hour.toString().padLeft(2, '0')}:'
        '${t.minute.toString().padLeft(2, '0')}:'
        '${t.second.toString().padLeft(2, '0')}';
    setState(() => _logs.add('[$ts] $line'));
  }

  String _csrfToken() {
    for (final pair in _cookies.split(';')) {
      final eq = pair.indexOf('=');
      if (eq < 0) continue;
      final name = pair.substring(0, eq).trim().toLowerCase();
      if (name == 'csrftoken' || name == 'csrf_token') {
        return pair.substring(eq + 1).trim();
      }
    }
    return '';
  }

  Map<String, String> _headers({bool json = false, String? referer}) {
    final cookie = _cookies.isNotEmpty ? _cookies : _cookieController.text.trim();
    final csrf = _csrfToken();
    return {
      'User-Agent': _kChromeUA,
      'Accept':
          'text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8',
      'Accept-Language': 'id-ID,id;q=0.9,en;q=0.8',
      'Referer': referer ?? 'https://shopee.co.id/',
      'x-api-source': 'pc',
      'af-ac-enc-dat': 'null',
      if (json) 'Content-Type': 'application/json',
      if (cookie.isNotEmpty) 'Cookie': cookie,
      if (csrf.isNotEmpty) 'X-CSRFToken': csrf,
    };
  }

  Future<void> _login() async {
    final cookie = _cookieController.text.trim();
    if (cookie.isEmpty) {
      _showSnack('Paste cookies dari browser yang sudah login Shopee dulu ya');
      return;
    }
    setState(() {
      _loggingIn = true;
      _loginInfo = null;
    });
    _term('Login dengan cookies...');
    try {
      final res = await http.get(
        Uri.parse('https://shopee.co.id/api/v4/account/basic/get_account_info'),
        headers: _headers(),
      ).timeout(const Duration(seconds: 20));
      _term('GET account_info -> HTTP ${res.statusCode}');
      String? username;
      String info = 'HTTP ${res.statusCode}';
      try {
        final body = jsonDecode(res.body);
        final data = body['data'];
        if (data is Map) {
          username = (data['user_name'] ??
                  data['username'] ??
                  data['display_name'] ??
                  data['name'])
              ?.toString();
        }
        if (body['error_msg'] != null && body['error_msg'] != '') {
          info += ' — ${body['error_msg']}';
        }
        _term('Respons: ${res.body.length > 300 ? res.body.substring(0, 300) : res.body}');
      } catch (_) {
        info += ' (respons bukan JSON)';
      }
      if (username != null && username.isNotEmpty) {
        setState(() {
          _username = username;
          _cookies = cookie;
          _loginInfo = null;
        });
        _term('Login berhasil: $username');
        _showSnack('Login berhasil: $_username');
        _sendCookiesToBackend(cookie);
      } else {
        setState(() {
          _username = null;
          _loginInfo = '$info — belum login / cookie tidak valid';
        });
        _term('Gagal: $_loginInfo');
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _username = null;
          _loginInfo = 'Gagal koneksi: $e';
        });
        _term('Gagal koneksi: $e');
      }
    } finally {
      if (mounted) setState(() => _loggingIn = false);
    }
  }

  Future<void> _checkProduct() async {
    var url = _urlController.text.trim();
    if (url.isEmpty) {
      _showSnack('Masukkan URL produk dulu ya');
      return;
    }
    if (!url.startsWith('http://') && !url.startsWith('https://')) {
      url = 'https://$url';
    }
    setState(() {
      _checkingProduct = true;
      _productResult = null;
    });
    _term('Cek URL produk: $url');
    try {
      final res = await http.get(Uri.parse(url), headers: _headers())
          .timeout(const Duration(seconds: 30));
      _term('GET $url -> HTTP ${res.statusCode} (${res.body.length} byte)');
      var title = '';
      final m = RegExp(r'<title[^>]*>([\s\S]*?)</title>', caseSensitive: false)
          .firstMatch(res.body);
      if (m != null) {
        title = m.group(1)!.replaceAll(RegExp(r'\s+'), ' ').trim();
        final short = title.length > 120 ? title.substring(0, 120) : title;
        setState(() {
          _productResult = 'HTTP ${res.statusCode} — akses '
              '${res.statusCode >= 200 && res.statusCode < 400 ? 'berhasil' : 'gagal'}\n'
              'Produk: $short';
        });
      } else {
        setState(() {
          _productResult = 'HTTP ${res.statusCode} — akses '
              '${res.statusCode >= 200 && res.statusCode < 400 ? 'berhasil' : 'gagal'}\n'
              '(tidak ada <title>)';
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() => _productResult = 'Gagal: $e');
        _term('Gagal cek produk: $e');
      }
    } finally {
      if (mounted) setState(() => _checkingProduct = false);
    }
  }

  String _formatRupiah(double value) {
    final s = value.round().toString();
    final b = StringBuffer();
    for (var i = 0; i < s.length; i++) {
      if (i > 0 && (s.length - i) % 3 == 0) b.write('.');
      b.write(s[i]);
    }
    return 'Rp $b';
  }

  String _formatSold(int n) {
    if (n >= 1000) {
      final rb = (n / 1000).toStringAsFixed(1);
      return '${rb.endsWith('.0') ? rb.substring(0, rb.length - 2) : rb}rb';
    }
    return '$n';
  }

  Color _checkoutColor() {
    switch (_checkoutStatus['state']) {
      case 'waiting_user':
        return Colors.green;
      case 'failed':
        return Colors.red;
      case 'running':
        return Colors.orange;
      default:
        return Colors.grey;
    }
  }

  String _checkoutStateLabel() {
    switch (_checkoutStatus['state']) {
      case 'waiting_user':
        return 'menunggu Anda — klik "Buat Pesanan" di jendela browser';
      case 'running':
        return 'berjalan...';
      case 'failed':
        return 'gagal';
      default:
        return 'idle';
    }
  }

  Future<void> _sendCookiesToBackend(String cookie) async {
    try {
      final res = await http
          .post(
            Uri.parse('$_kBackendBase/api/cookies'),
            headers: {'Content-Type': 'application/json'},
            body: jsonEncode({'cookies': cookie}),
          )
          .timeout(const Duration(seconds: 10));
      _term('Backend cookies -> HTTP ${res.statusCode}');
    } catch (e) {
      _term('Backend tidak terhubung ($e) — jalankan: python backend/app.py');
    }
  }

  Future<void> _resetProfile() async {
    setState(() {
      _resettingProfile = true;
      _resetInfo = null;
    });
    _term('Reset profil browser...');
    try {
      final res = await http
          .post(Uri.parse('$_kBackendBase/api/reset-profile'))
          .timeout(const Duration(seconds: 10));
      _term('Backend reset-profile -> HTTP ${res.statusCode}');
      final body = jsonDecode(res.body);
      if (body is Map && body['error'] != null) {
        final msg = body['message'] is String ? body['message'] as String : 'Gagal';
        setState(() => _resetInfo = msg);
        _term('Reset profile error: $msg');
        return;
      }
      if (body is Map && body['ok'] == true) {
        final msg = body['message'] is String
            ? body['message'] as String
            : 'Profil browser di-reset. Sesi berikutnya memulai profil baru.';
        _showSnack(msg);
        _term('Reset profile berhasil: $msg');
      } else {
        final msg = body is Map && body['message'] is String
            ? body['message'] as String
            : 'Gagal reset profil browser';
        setState(() => _resetInfo = msg);
        _term('Reset profile gagal: $msg');
      }
    } catch (e) {
      if (mounted) {
        setState(() => _resetInfo = 'Backend tidak terhubung: $e');
        _term('Gagal reset profil: $e');
      }
    } finally {
      if (mounted) setState(() => _resettingProfile = false);
    }
  }

  Future<void> _searchItems() async {
    final kw = _searchKeywordController.text.trim();
    if (kw.isEmpty) {
      _showSnack('Masukkan kata kunci dulu ya');
      return;
    }
    final sort = _sortOptions[_sortIndex];
    setState(() {
      _searching = true;
      _searchError = null;
    });
    _term('Cari: "$kw" (${sort.label}) via backend');
    try {
      final url = '$_kBackendBase/api/search'
          '?q=${Uri.encodeQueryComponent(kw)}&sort=${sort.key}';
      final res = await http
          .get(Uri.parse(url))
          .timeout(const Duration(seconds: 60));
      _term('GET $url -> HTTP ${res.statusCode}');
      final body = jsonDecode(res.body);
      if (body is Map && body['error'] != null) {
        final msg = body['message'] is String ? body['message'] as String : 'Gagal';
        setState(() => _searchError = msg);
        _term('Search error: $msg');
        return;
      }
      final items = body is Map ? body['items'] as List? : null;
      final results = <_ShopItem>[];
      if (items != null) {
        for (final it in items) {
          if (it is! Map) continue;
          final itemid = it['itemid'];
          final shopid = it['shopid'];
          final name = it['name'];
          final price = it['price'];
          if (itemid is! int || shopid is! int) continue;
          if (name is! String || price is! num) continue;
          results.add(_ShopItem(
            name: name,
            price: price.toDouble(),
            imageUrl: it['image_url'] is String ? it['image_url'] as String : '',
            sold: it['sold'] is int ? it['sold'] as int : 0,
            location: it['location'] is String ? it['location'] as String : '',
            rating: it['rating'] is num ? (it['rating'] as num).toDouble() : 0,
            itemid: itemid,
            shopid: shopid,
          ));
        }
      }
      setState(() => _searchResults = results);
      _term('Ditemukan ${results.length} produk');
      if (results.isEmpty) {
        _showSnack('Tidak ada hasil untuk "$kw"');
      }
    } catch (e) {
      if (mounted) {
        setState(() => _searchError = 'Backend tidak terhubung: $e');
        _term('Gagal cari: $e');
      }
    } finally {
      if (mounted) setState(() => _searching = false);
    }
  }

  String _formatEpoch(int epoch) {
    final t = DateTime.fromMillisecondsSinceEpoch(epoch * 1000).toLocal();
    final h = t.hour.toString().padLeft(2, '0');
    final m = t.minute.toString().padLeft(2, '0');
    return '$h:$m';
  }

  /// Parse a raw flash-sale item list (the `items` or `cheapest` field of
  /// /api/flash_sale) into [_FlashItem]s, skipping malformed entries.
  List<_FlashItem> _parseFlashItems(List? items) {
    final flashItems = <_FlashItem>[];
    if (items != null) {
      for (final it in items) {
        if (it is! Map) continue;
        final itemid = it['itemid'];
        final shopid = it['shopid'];
        final name = it['name'];
        final price = it['price'];
        if (itemid is! int || shopid is! int) continue;
        if (name is! String || price is! num) continue;
        flashItems.add(_FlashItem(
          name: name,
          price: price.toDouble(),
          originalPrice: it['original_price'] is num
              ? (it['original_price'] as num).toDouble()
              : price.toDouble(),
          discount: it['discount'] is num ? (it['discount'] as num).round() : 0,
          imageUrl: it['image_url'] is String ? it['image_url'] as String : '',
          sold: it['sold'] is int ? it['sold'] as int : 0,
          stock: it['stock'] is int ? it['stock'] as int : 0,
          location: it['location'] is String ? it['location'] as String : '',
          rating: it['rating'] is num ? (it['rating'] as num).toDouble() : 0,
          itemid: itemid,
          shopid: shopid,
        ));
      }
    }
    return flashItems;
  }

  Future<void> _loadFlashSale() async {
    setState(() {
      _flashLoading = true;
      _flashError = null;
    });
    _term('Muat flash sale via backend...');
    try {
      final res = await http
          .get(Uri.parse('$_kBackendBase/api/flash_sale'))
          .timeout(const Duration(seconds: 60));
      _term('GET flash_sale -> HTTP ${res.statusCode}');
      final body = jsonDecode(res.body);
      if (body is Map && body['error'] != null) {
        final msg = body['message'] is String ? body['message'] as String : 'Gagal';
        setState(() => _flashError = msg);
        _term('Flash sale error: $msg');
        return;
      }
      final sessions = body is Map ? body['sessions'] as List? : null;
      final current = body is Map ? body['current'] : null;
      String? info;
      if (current is Map) {
        final st = current['start_time'];
        final et = current['end_time'];
        if (st is int && et is int) {
          info = 'Sesi ${_formatEpoch(st)} - ${_formatEpoch(et)}';
        }
      }
      if (info == null && sessions != null && sessions.isNotEmpty) {
        info = '${sessions.length} sesi tersedia';
      }
      final items = body is Map ? body['items'] as List? : null;
      final cheapest = body is Map ? body['cheapest'] as List? : null;
      setState(() {
        _flashSessionInfo = info;
        _flashItems = _parseFlashItems(items);
        _cheapestItems = _parseFlashItems(cheapest);
      });
      _term('Flash sale: ${_flashItems.length} item'
          ' (${_cheapestItems.length} termurah)');
    } catch (e) {
      if (mounted) {
        setState(() => _flashError = 'Backend tidak terhubung: $e');
        _term('Gagal muat flash sale: $e');
      }
    } finally {
      if (mounted) setState(() => _flashLoading = false);
    }
  }

  Future<void> _loadMonitor() async {
    if (_monitorLoading) return; // poll in flight — skip this tick
    setState(() {
      _monitorLoading = true;
      _monitorInfo = null;
    });
    _term('Muat monitor flash sale...');
    try {
      final res = await http
          .get(Uri.parse('$_kBackendBase/api/monitor'))
          .timeout(const Duration(seconds: 10));
      _term('GET monitor -> HTTP ${res.statusCode}');
      final body = jsonDecode(res.body);
      if (body is Map && body['error'] != null) {
        final msg = body['message'] is String ? body['message'] as String : 'Gagal';
        setState(() => _monitorInfo = msg);
        _term('Monitor error: $msg');
        return;
      }
      final items = body is Map ? body['hot_items'] as List? : null;
      final hotItems = <Map<String, dynamic>>[];
      if (items != null) {
        for (final it in items) {
          if (it is! Map) continue;
          hotItems.add(Map<String, dynamic>.from(it));
        }
      }
      final checkout = body is Map ? body['checkout'] : null;
      final enabled = body is Map ? body['enabled'] : null;
      final autoCheckout = body is Map ? body['auto_checkout'] : null;
      final maxPrice = body is Map ? body['max_price'] : null;
      setState(() {
        _hotItems = hotItems;
        _checkoutStatus = checkout is Map
            ? Map<String, dynamic>.from(checkout)
            : const {};
        if (enabled is bool) _monitorEnabled = enabled;
        if (autoCheckout is bool) _autoCheckoutEnabled = autoCheckout;
        // Don't clobber what the user is typing in the price field.
        if (maxPrice is num && !_maxPriceFocus.hasFocus) {
          final txt = maxPrice.toDouble().round().toString();
          if (_maxPriceController.text != txt) _maxPriceController.text = txt;
        }
      });
      _term('Monitor: ${hotItems.length} item murah');
    } catch (e) {
      if (mounted) {
        setState(() => _monitorInfo = 'Backend tidak terhubung: $e');
        _term('Gagal muat monitor: $e');
      }
    } finally {
      if (mounted) setState(() => _monitorLoading = false);
    }
  }

  /// Send one or more monitor settings changes to the backend. Optimistic
  /// callers already flipped their toggle locally; after the save we re-fetch
  /// `/api/monitor` so the card always reflects server truth. Rapid taps are
  /// debounced via [_savingSettings].
  Future<void> _saveSettings(Map<String, dynamic> changes) async {
    if (_savingSettings) return;
    setState(() => _savingSettings = true);
    _term('Simpan pengaturan monitor: $changes');
    try {
      final res = await http
          .post(
            Uri.parse('$_kBackendBase/api/monitor/settings'),
            headers: {'Content-Type': 'application/json'},
            body: jsonEncode(changes),
          )
          .timeout(const Duration(seconds: 10));
      _term('Backend monitor/settings -> HTTP ${res.statusCode}');
      final body = jsonDecode(res.body);
      if (body is Map && body['ok'] == true) {
        _term('Pengaturan monitor disimpan');
      } else {
        final msg = body is Map && body['message'] is String
            ? body['message'] as String
            : 'Gagal simpan pengaturan monitor';
        _showSnack(msg);
        _term('Simpan pengaturan gagal: $msg');
      }
      await _loadMonitor(); // reflect server truth (also reverts on error)
    } catch (e) {
      if (mounted) {
        _showSnack('Backend tidak terhubung: $e');
        _term('Gagal simpan pengaturan: $e');
        await _loadMonitor();
      }
    } finally {
      if (mounted) setState(() => _savingSettings = false);
    }
  }

  void _submitMaxPrice() {
    final raw = _maxPriceController.text.trim().replaceAll('.', '');
    final v = double.tryParse(raw);
    if (v == null || v <= 0) {
      _showSnack('Harga maksimal harus angka positif');
      return;
    }
    _saveSettings({'max_price': v});
  }

  Future<void> _triggerCheckout(Map<String, dynamic> item) async {
    final itemid = item['itemid'];
    final shopid = item['shopid'];
    if (itemid is! int || shopid is! int) {
      _showSnack('Item tidak punya itemid/shopid — tidak bisa checkout');
      return;
    }
    _term('Checkout item $itemid (shop $shopid)...');
    try {
      final res = await http
          .post(
            Uri.parse('$_kBackendBase/api/checkout'),
            headers: {'Content-Type': 'application/json'},
            body: jsonEncode({'itemid': itemid, 'shopid': shopid}),
          )
          .timeout(const Duration(seconds: 10));
      _term('Backend checkout -> HTTP ${res.statusCode}');
      final body = jsonDecode(res.body);
      if (body is Map && body['ok'] == true) {
        final msg = body['message'] is String
            ? body['message'] as String
            : 'Checkout dimulai';
        _showSnack(msg);
        _term('Checkout berhasil: $msg');
      } else {
        final msg = body is Map && body['message'] is String
            ? body['message'] as String
            : 'Checkout gagal';
        _showSnack(msg);
        _term('Checkout gagal: $msg');
      }
    } catch (e) {
      if (mounted) {
        _showSnack('Backend tidak terhubung: $e');
        _term('Gagal checkout: $e');
      }
    }
  }

  Future<void> _runBuy() async {
    if (_cookies.isEmpty) {
      _showSnack('Login dulu: paste cookies lalu Masuk');
      return;
    }
    var url = _urlController.text.trim();
    if (url.isEmpty) {
      _showSnack('Masukkan URL produk dulu ya');
      return;
    }
    if (!url.startsWith('http://') && !url.startsWith('https://')) {
      url = 'https://$url';
    }

    var script = File('tool/buy/buy.mjs');
    if (!script.existsSync()) {
      script = File('${Directory.current.path}/tool/buy/buy.mjs');
    }
    if (!script.existsSync()) {
      _showSnack('tool/buy/buy.mjs tidak ditemukan');
      return;
    }

    setState(() {
      _buying = true;
      _buyInfo = null;
    });
    _term('=== Auto Beli (Chrome headless) ===');
    _term('URL: $url');

    final process = await Process.start('node', [
      script.absolute.path,
      '--cookies',
      _cookies,
      '--url',
      url,
      if (_selVarianController.text.trim().isNotEmpty)
        '--sel-warna',
      if (_selVarianController.text.trim().isNotEmpty)
        _selVarianController.text.trim(),
      if (_headful) '--headed',
    ]);

    String? jsonLine;
    final sub = <StreamSubscription<String>>[];
    void pipe(Stream<String> stream) {
      sub.add(stream.listen((line) {
        final t = line.trim();
        if (t.isEmpty) return;
        if (t.startsWith('{')) {
          jsonLine = t;
        } else {
          _term(t);
        }
      }));
    }

    pipe(process.stdout.transform(const SystemEncoding().decoder)
        .transform(const LineSplitter()));
    pipe(process.stderr.transform(const SystemEncoding().decoder)
        .transform(const LineSplitter()));

    final code = await process.exitCode.timeout(const Duration(seconds: 120));
    _term('node selesai (exit $code)');

    if (jsonLine != null) {
      try {
        final map = jsonDecode(jsonLine!) as Map<String, dynamic>;
        final parts = <String>[
          if (map['clicked'] == true)
            '✓ Tombol "${map['clickedLabel'] ?? 'beli'}" berhasil diklik'
          else if (map['clicked'] == false)
            'Tombol beli tidak ditemukan',
          if (map['buttonText'] != null) 'Tombol: ${map['buttonText']}',
          if ((map['variantsPicked'] ?? 0) > 0)
            '✓ ${map['variantsPicked']} opsi varian dipilih otomatis',
          if (map['checkout'] == true) '✓ Checkout terbuka',
          if (map['captcha'] == true ||
              (map['url'] as String? ?? '').contains('/verify/'))
            'Shopee meminta verifikasi — centang "Tampilkan Chrome" lalu coba lagi',
          if (map['note'] != null) map['note'] as String,
          if (map['error'] != null) 'Error: ${map['error']}',
          'URL akhir: ${map['url']}',
        ];
        if (mounted) setState(() => _buyInfo = parts.join('\n'));
      } catch (_) {}
    } else {
      if (mounted) setState(() => _buyInfo = 'Tidak ada hasil JSON dari script.');
    }
    for (final s in sub) {
      await s.cancel();
    }
    if (mounted) setState(() => _buying = false);
  }

  void _clearLog() => setState(() => _logs.clear());

  void _showSnack(String message) {
    ScaffoldMessenger.of(context)
      ..hideCurrentSnackBar()
      ..showSnackBar(SnackBar(content: Text(message)));
  }

  Widget _buildHeader() {
    return Container(
      color: Colors.orange.shade600,
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      child: Row(
        children: [
          const Icon(Icons.shop, color: Colors.white),
          const SizedBox(width: 8),
          const Text('Shopee',
              style: TextStyle(
                  color: Colors.white,
                  fontSize: 18,
                  fontWeight: FontWeight.bold)),
          const Spacer(),
          if (_username != null)
            Flexible(
              child: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  const Icon(Icons.check_circle, color: Colors.white, size: 16),
                  const SizedBox(width: 4),
                  Flexible(
                    child: Text(
                      _username!,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(color: Colors.white, fontSize: 13),
                    ),
                  ),
                ],
              ),
            ),
        ],
      ),
    );
  }

  Widget _buildLoginCard() {
    final loggedIn = _username != null;
    return Card(
      margin: const EdgeInsets.all(12),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Icon(
                  loggedIn ? Icons.check_circle : Icons.person_outline,
                  color: loggedIn ? Colors.green : Colors.grey,
                ),
                const SizedBox(width: 8),
                const Expanded(
                  child: Text('Login dengan Cookies',
                      style:
                          TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
                ),
              ],
            ),
            const SizedBox(height: 4),
            const Text(
              'Salin cookie dari browser (sudah login Shopee): '
              'DevTools → Application → Cookies → shopee.co.id → salin semua.',
              style: TextStyle(fontSize: 12, color: Colors.grey),
            ),
            const SizedBox(height: 12),
            TextField(
              controller: _cookieController,
              maxLines: 4,
              minLines: 3,
              style: const TextStyle(fontFamily: 'monospace', fontSize: 12),
              decoration: const InputDecoration(
                hintText: 'SPC_F=...; SPC_ST=...; ...',
                border: OutlineInputBorder(),
                isDense: true,
              ),
            ),
            const SizedBox(height: 12),
            Row(
              children: [
                FilledButton.icon(
                  onPressed: _loggingIn ? null : _login,
                  icon: _loggingIn
                      ? const SizedBox(
                          width: 14,
                          height: 14,
                          child: CircularProgressIndicator(strokeWidth: 2),
                        )
                      : const Icon(Icons.login),
                  label: Text(loggedIn ? 'Cek ulang' : 'Masuk'),
                ),
                const SizedBox(width: 8),
                FilledButton.tonalIcon(
                  onPressed: _resettingProfile ? null : _resetProfile,
                  icon: _resettingProfile
                      ? const SizedBox(
                          width: 14,
                          height: 14,
                          child: CircularProgressIndicator(strokeWidth: 2),
                        )
                      : const Icon(Icons.refresh),
                  label: const Text('Reset profil browser'),
                ),
              ],
            ),
            if (loggedIn) ...[
              const SizedBox(height: 12),
              const Text('Login berhasil',
                  style: TextStyle(fontWeight: FontWeight.bold)),
              Row(
                children: [
                  const Text('Halo, '),
                  Text(_username!,
                      style: const TextStyle(
                          fontWeight: FontWeight.bold, fontSize: 16)),
                  const SizedBox(width: 6),
                  const Icon(Icons.verified, size: 16, color: Colors.green),
                ],
              ),
            ],
            if (_loginInfo != null) ...[
              const SizedBox(height: 8),
              Text(_loginInfo!,
                  style: const TextStyle(fontSize: 12, color: Colors.red)),
            ],
            if (_resetInfo != null) ...[
              const SizedBox(height: 8),
              Text(_resetInfo!,
                  style: const TextStyle(fontSize: 12, color: Colors.red)),
            ],
          ],
        ),
      ),
    );
  }

  Widget _buildProductCard() {
    return Card(
      margin: const EdgeInsets.fromLTRB(12, 0, 12, 12),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text('Cek URL Produk',
                style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
            const SizedBox(height: 8),
            Row(
              children: [
                Expanded(
                  child: TextField(
                    controller: _urlController,
                    keyboardType: TextInputType.url,
                    textInputAction: TextInputAction.go,
                    decoration: const InputDecoration(
                      hintText: 'shopee.co.id/product/12345678',
                      border: OutlineInputBorder(),
                      isDense: true,
                    ),
                    onSubmitted: (_) => _checkProduct(),
                  ),
                ),
                const SizedBox(width: 8),
                IconButton.filled(
                  onPressed: _checkingProduct ? null : _checkProduct,
                  icon: _checkingProduct
                      ? const SizedBox(
                          width: 14,
                          height: 14,
                          child: CircularProgressIndicator(strokeWidth: 2),
                        )
                      : const Icon(Icons.search),
                  tooltip: 'Cek produk',
                ),
              ],
            ),
            if (_productResult != null) ...[
              const SizedBox(height: 12),
              Container(
                width: double.infinity,
                padding: const EdgeInsets.all(12),
                decoration: BoxDecoration(
                  color: Colors.blueGrey.shade50,
                  borderRadius: BorderRadius.circular(8),
                ),
                child: SelectableText(
                  _productResult!,
                  style: const TextStyle(fontFamily: 'monospace', fontSize: 13),
                ),
              ),
            ],
            const SizedBox(height: 16),
            TextField(
              controller: _selVarianController,
              decoration: const InputDecoration(
                labelText: 'Varian (opsional)',
                hintText:
                    'Kosongkan = otomatis pilih opsi ke-1 tiap grup | isi aria-label / selector utk pilihan spesifik',
                border: OutlineInputBorder(),
                isDense: true,
              ),
            ),
            const SizedBox(height: 8),
            Row(
              children: [
                Checkbox(
                  value: _headful,
                  onChanged: (v) => setState(() => _headful = v ?? false),
                ),
                const Expanded(
                  child: Text(
                    'Tampilkan jendela Chrome (untuk CAPTCHA / verifikasi manual)',
                    style: TextStyle(fontSize: 12),
                  ),
                ),
              ],
            ),
            FilledButton.tonalIcon(
              onPressed: _buying ? null : _runBuy,
              icon: _buying
                  ? const SizedBox(
                      width: 14,
                      height: 14,
                      child: CircularProgressIndicator(strokeWidth: 2),
                    )
                  : const Icon(Icons.shopping_cart),
              label: const Text('Auto Beli Sekarang (klik buy, headless)'),
            ),
            if (_buyInfo != null) ...[
              const SizedBox(height: 12),
              Container(
                width: double.infinity,
                padding: const EdgeInsets.all(12),
                decoration: BoxDecoration(
                  color: Colors.green.shade50,
                  borderRadius: BorderRadius.circular(8),
                ),
                child: SelectableText(
                  _buyInfo!,
                  style: const TextStyle(fontFamily: 'monospace', fontSize: 12),
                ),
              ),
            ],
            const SizedBox(height: 8),
            const Text(
              'Chrome headless berjalan di background (tanpa jendela) — '
              'log lengkap tampil di panel Terminal.',
              style: TextStyle(fontSize: 12, color: Colors.grey),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildSearchCard() {
    return Card(
      margin: const EdgeInsets.fromLTRB(12, 0, 12, 12),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text('Cari Produk',
                style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
            const SizedBox(height: 8),
            Row(
              children: [
                Expanded(
                  child: TextField(
                    controller: _searchKeywordController,
                    textInputAction: TextInputAction.search,
                    decoration: const InputDecoration(
                      hintText: 'contoh: iphone 13',
                      border: OutlineInputBorder(),
                      isDense: true,
                    ),
                    onSubmitted: (_) => _searchItems(),
                  ),
                ),
                const SizedBox(width: 8),
                DropdownButton<int>(
                  value: _sortIndex,
                  items: [
                    for (var i = 0; i < _sortOptions.length; i++)
                      DropdownMenuItem(value: i, child: Text(_sortOptions[i].label)),
                  ],
                  onChanged: (v) {
                    if (v != null) setState(() => _sortIndex = v);
                  },
                ),
                const SizedBox(width: 8),
                IconButton.filled(
                  onPressed: _searching ? null : _searchItems,
                  icon: _searching
                      ? const SizedBox(
                          width: 14,
                          height: 14,
                          child: CircularProgressIndicator(strokeWidth: 2),
                        )
                      : const Icon(Icons.search),
                  tooltip: 'Cari',
                ),
              ],
            ),
            if (_searchError != null) ...[
              const SizedBox(height: 8),
              Text(_searchError!,
                  style: const TextStyle(fontSize: 12, color: Colors.red)),
            ],
            if (_searchResults.isNotEmpty) ...[
              const SizedBox(height: 12),
              Text('${_searchResults.length} hasil — ketuk untuk memilih',
                  style: const TextStyle(fontSize: 12, color: Colors.grey)),
              const SizedBox(height: 4),
              Container(
                height: 380,
                decoration: BoxDecoration(
                  border: Border.all(color: Colors.grey.shade300),
                  borderRadius: BorderRadius.circular(8),
                ),
                child: ListView.separated(
                  itemCount: _searchResults.length,
                  separatorBuilder: (_, _) =>
                      Divider(height: 1, color: Colors.grey.shade200),
                  itemBuilder: (context, i) {
                    final item = _searchResults[i];
                    return InkWell(
                      onTap: () {
                        _urlController.text = item.url;
                        _showSnack('URL produk terisi: ${item.url}');
                      },
                      child: Padding(
                        padding: const EdgeInsets.all(8),
                        child: Row(
                          children: [
                            ClipRRect(
                              borderRadius: BorderRadius.circular(6),
                              child: SizedBox(
                                width: 56,
                                height: 56,
                                child: item.imageUrl.isEmpty
                                    ? Container(
                                        color: Colors.grey.shade200,
                                        child: const Icon(Icons.image_not_supported,
                                            color: Colors.grey),
                                      )
                                    : Image.network(
                                        item.imageUrl,
                                        fit: BoxFit.cover,
                                        errorBuilder: (_, _, _) => Container(
                                          color: Colors.grey.shade200,
                                          child: const Icon(
                                              Icons.image_not_supported,
                                              color: Colors.grey),
                                        ),
                                      ),
                              ),
                            ),
                            const SizedBox(width: 10),
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(
                                    item.name,
                                    maxLines: 2,
                                    overflow: TextOverflow.ellipsis,
                                    style: const TextStyle(fontSize: 13),
                                  ),
                                  const SizedBox(height: 4),
                                  Text(
                                    _formatRupiah(item.price),
                                    style: TextStyle(
                                      fontSize: 14,
                                      fontWeight: FontWeight.bold,
                                      color: Colors.orange.shade800,
                                    ),
                                  ),
                                  const SizedBox(height: 2),
                                  Row(
                                    children: [
                                      if (item.rating > 0) ...[
                                        const Icon(Icons.star,
                                            size: 12, color: Colors.amber),
                                        const SizedBox(width: 2),
                                        Text(
                                          item.rating.toStringAsFixed(1),
                                          style: const TextStyle(
                                              fontSize: 11, color: Colors.grey),
                                        ),
                                        const SizedBox(width: 8),
                                      ],
                                      Text(
                                        'Terjual ${_formatSold(item.sold)}',
                                        style: const TextStyle(
                                            fontSize: 11, color: Colors.grey),
                                      ),
                                      const Spacer(),
                                      if (item.location.isNotEmpty)
                                        Text(
                                          item.location,
                                          style: const TextStyle(
                                              fontSize: 11, color: Colors.grey),
                                        ),
                                    ],
                                  ),
                                ],
                              ),
                            ),
                          ],
                        ),
                      ),
                    );
                  },
                ),
              ),
            ],
          ],
        ),
      ),
    );
  }

  Widget _buildFlashSaleCard() {
    // The list shown depends on the "Termurah" toggle: the backend's
    // `cheapest` (top 20 by price asc) or the default Shopee order.
    final displayItems = _cheapestView ? _cheapestItems : _flashItems;
    return Card(
      margin: const EdgeInsets.fromLTRB(12, 0, 12, 12),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.bolt, color: Colors.orange),
                const SizedBox(width: 6),
                const Text('Flash Sale',
                    style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
                const Spacer(),
                if (_flashSessionInfo != null)
                  Text(_flashSessionInfo!,
                      style: const TextStyle(fontSize: 12, color: Colors.grey)),
                const SizedBox(width: 8),
                IconButton.filled(
                  onPressed: _flashLoading ? null : _loadFlashSale,
                  icon: _flashLoading
                      ? const SizedBox(
                          width: 14,
                          height: 14,
                          child: CircularProgressIndicator(strokeWidth: 2),
                        )
                      : const Icon(Icons.refresh),
                  tooltip: 'Muat flash sale',
                ),
              ],
            ),
            const SizedBox(height: 4),
            const Text(
              'Item diskon dari sesi flash sale aktif/berikutnya — '
              'ketuk untuk memilih, lalu Auto Beli.',
              style: TextStyle(fontSize: 12, color: Colors.grey),
            ),
            if (_flashError != null) ...[
              const SizedBox(height: 8),
              Text(_flashError!,
                  style: const TextStyle(fontSize: 12, color: Colors.red)),
            ],
            if (_cheapestItems.isNotEmpty) ...[
              const SizedBox(height: 12),
              Row(
                children: [
                  FilterChip(
                    label: const Text('Termurah'),
                    selected: _cheapestView,
                    onSelected: (v) => setState(() => _cheapestView = v),
                  ),
                  const SizedBox(width: 8),
                  FilterChip(
                    label: const Text('Default'),
                    selected: !_cheapestView,
                    onSelected: (v) => setState(() => _cheapestView = !v),
                  ),
                ],
              ),
            ],
            if (displayItems.isNotEmpty) ...[
              const SizedBox(height: 12),
              Container(
                height: 380,
                decoration: BoxDecoration(
                  border: Border.all(color: Colors.grey.shade300),
                  borderRadius: BorderRadius.circular(8),
                ),
                child: ListView.separated(
                  itemCount: displayItems.length,
                  separatorBuilder: (_, _) =>
                      Divider(height: 1, color: Colors.grey.shade200),
                  itemBuilder: (context, i) {
                    final item = displayItems[i];
                    return InkWell(
                      onTap: () {
                        _urlController.text = item.url;
                        _showSnack('URL produk terisi: ${item.url}');
                      },
                      child: Padding(
                        padding: const EdgeInsets.all(8),
                        child: Row(
                          children: [
                            ClipRRect(
                              borderRadius: BorderRadius.circular(6),
                              child: SizedBox(
                                width: 56,
                                height: 56,
                                child: item.imageUrl.isEmpty
                                    ? Container(
                                        color: Colors.grey.shade200,
                                        child: const Icon(Icons.image_not_supported,
                                            color: Colors.grey),
                                      )
                                    : Image.network(
                                        item.imageUrl,
                                        fit: BoxFit.cover,
                                        errorBuilder: (_, _, _) => Container(
                                          color: Colors.grey.shade200,
                                          child: const Icon(
                                              Icons.image_not_supported,
                                              color: Colors.grey),
                                        ),
                                      ),
                              ),
                            ),
                            const SizedBox(width: 10),
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(
                                    item.name,
                                    maxLines: 2,
                                    overflow: TextOverflow.ellipsis,
                                    style: const TextStyle(fontSize: 13),
                                  ),
                                  const SizedBox(height: 4),
                                  Row(
                                    children: [
                                      Text(
                                        _formatRupiah(item.price),
                                        style: TextStyle(
                                          fontSize: 14,
                                          fontWeight: FontWeight.bold,
                                          color: Colors.orange.shade800,
                                        ),
                                      ),
                                      const SizedBox(width: 6),
                                      if (item.originalPrice > item.price)
                                        Text(
                                          _formatRupiah(item.originalPrice),
                                          style: const TextStyle(
                                            fontSize: 11,
                                            color: Colors.grey,
                                            decoration:
                                                TextDecoration.lineThrough,
                                          ),
                                        ),
                                      if (item.discount > 0) ...[
                                        const SizedBox(width: 6),
                                        Container(
                                          padding: const EdgeInsets.symmetric(
                                              horizontal: 4, vertical: 1),
                                          decoration: BoxDecoration(
                                            color: Colors.red.shade50,
                                            borderRadius:
                                                BorderRadius.circular(4),
                                          ),
                                          child: Text(
                                            '-${item.discount}%',
                                            style: const TextStyle(
                                                fontSize: 11,
                                                color: Colors.red,
                                                fontWeight: FontWeight.bold),
                                          ),
                                        ),
                                      ],
                                    ],
                                  ),
                                  const SizedBox(height: 2),
                                  Row(
                                    children: [
                                      Text(
                                        'Terjual ${_formatSold(item.sold)}',
                                        style: const TextStyle(
                                            fontSize: 11, color: Colors.grey),
                                      ),
                                      if (item.stock > 0) ...[
                                        const SizedBox(width: 8),
                                        Text(
                                          'Stok ${_formatSold(item.stock)}',
                                          style: const TextStyle(
                                              fontSize: 11, color: Colors.grey),
                                        ),
                                      ],
                                      const Spacer(),
                                      if (item.location.isNotEmpty)
                                        Text(
                                          item.location,
                                          style: const TextStyle(
                                              fontSize: 11, color: Colors.grey),
                                        ),
                                    ],
                                  ),
                                ],
                              ),
                            ),
                          ],
                        ),
                      ),
                    );
                  },
                ),
              ),
            ],
          ],
        ),
      ),
    );
  }

  Widget _buildMonitorCard() {
    return Card(
      margin: const EdgeInsets.fromLTRB(12, 0, 12, 12),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.local_fire_department, color: Colors.orange),
                const SizedBox(width: 6),
                const Text('Monitor Flash Sale',
                    style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold)),
                const Spacer(),
                if (_monitorLoading)
                  const SizedBox(
                    width: 14,
                    height: 14,
                    child: CircularProgressIndicator(strokeWidth: 2),
                  ),
              ],
            ),
            const SizedBox(height: 4),
            const Text(
              'Item flash sale murah (≤ ambang harga) yang baru muncul — '
              'di-poll otomatis dari backend tiap beberapa detik. '
              'Ketuk item untuk checkout (berhenti sebelum klik "Buat Pesanan").',
              style: TextStyle(fontSize: 12, color: Colors.grey),
            ),
            const SizedBox(height: 10),
            Row(
              children: [
                Switch(
                  value: _monitorEnabled,
                  onChanged: _savingSettings
                      ? null
                      : (v) {
                          setState(() => _monitorEnabled = v);
                          _saveSettings({'enabled': v});
                        },
                ),
                const SizedBox(width: 4),
                const Expanded(
                  child: Text('Monitor aktif',
                      style: TextStyle(fontSize: 13)),
                ),
              ],
            ),
            Row(
              children: [
                Switch(
                  value: _autoCheckoutEnabled,
                  onChanged: _savingSettings
                      ? null
                      : (v) {
                          setState(() => _autoCheckoutEnabled = v);
                          _saveSettings({'auto_checkout': v});
                        },
                ),
                const SizedBox(width: 4),
                const Expanded(
                  child: Text('Auto-checkout',
                      style: TextStyle(fontSize: 13)),
                ),
              ],
            ),
            Row(
              children: [
                const Expanded(
                  child: Text('Harga maksimal (Rp)',
                      style: TextStyle(fontSize: 13)),
                ),
                SizedBox(
                  width: 140,
                  child: TextField(
                    controller: _maxPriceController,
                    focusNode: _maxPriceFocus,
                    keyboardType: TextInputType.number,
                    textInputAction: TextInputAction.done,
                    decoration: const InputDecoration(
                      isDense: true,
                      border: OutlineInputBorder(),
                      contentPadding: EdgeInsets.symmetric(
                          horizontal: 8, vertical: 6),
                    ),
                    onSubmitted: (_) => _submitMaxPrice(),
                  ),
                ),
              ],
            ),
            if (_checkoutStatus.isNotEmpty) ...[
              const SizedBox(height: 8),
              Container(
                width: double.infinity,
                padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
                decoration: BoxDecoration(
                  color: _checkoutColor().withValues(alpha: 0.08),
                  borderRadius: BorderRadius.circular(8),
                ),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Icon(Icons.shopping_cart_checkout,
                        size: 16, color: _checkoutColor()),
                    const SizedBox(width: 6),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            'Checkout: ${_checkoutStateLabel()}',
                            style: TextStyle(
                              fontSize: 12,
                              fontWeight: FontWeight.bold,
                              color: _checkoutColor(),
                            ),
                          ),
                          if ((_checkoutStatus['message'] is String) &&
                              (_checkoutStatus['message'] as String)
                                  .isNotEmpty) ...[
                            const SizedBox(height: 2),
                            Text(_checkoutStatus['message'] as String,
                                style: const TextStyle(
                                    fontSize: 11, color: Colors.grey)),
                          ],
                        ],
                      ),
                    ),
                  ],
                ),
              ),
            ],
            if (_monitorInfo != null) ...[
              const SizedBox(height: 8),
              Text(_monitorInfo!,
                  style: const TextStyle(fontSize: 12, color: Colors.red)),
            ],
            if (_monitorInfo == null && _hotItems.isEmpty) ...[
              const SizedBox(height: 12),
              const Text('Belum ada item murah terdeteksi',
                  style: TextStyle(fontSize: 12, color: Colors.grey)),
            ],
            if (_hotItems.isNotEmpty) ...[
              const SizedBox(height: 12),
              Container(
                height: 300,
                decoration: BoxDecoration(
                  border: Border.all(color: Colors.grey.shade300),
                  borderRadius: BorderRadius.circular(8),
                ),
                child: ListView.separated(
                  itemCount: _hotItems.length,
                  separatorBuilder: (_, _) =>
                      Divider(height: 1, color: Colors.grey.shade200),
                  itemBuilder: (context, i) {
                    final item = _hotItems[i];
                    final name = item['name'] is String ? item['name'] as String : '';
                    final price =
                        item['price'] is num ? (item['price'] as num).toDouble() : 0.0;
                    final url = item['url'] is String ? item['url'] as String : '';
                    return InkWell(
                      onTap: () => _triggerCheckout(item),
                      child: Padding(
                        padding: const EdgeInsets.all(8),
                        child: Row(
                          children: [
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(
                                    name.isEmpty ? '(tanpa nama)' : name,
                                    maxLines: 2,
                                    overflow: TextOverflow.ellipsis,
                                    style: const TextStyle(fontSize: 13),
                                  ),
                                  const SizedBox(height: 4),
                                  Text(
                                    _formatRupiah(price),
                                    style: TextStyle(
                                      fontSize: 14,
                                      fontWeight: FontWeight.bold,
                                      color: Colors.orange.shade800,
                                    ),
                                  ),
                                  const SizedBox(height: 2),
                                  Text(
                                    url,
                                    maxLines: 1,
                                    overflow: TextOverflow.ellipsis,
                                    style: const TextStyle(
                                        fontSize: 11, color: Colors.grey),
                                  ),
                                ],
                              ),
                            ),
                          ],
                        ),
                      ),
                    );
                  },
                ),
              ),
            ],
          ],
        ),
      ),
    );
  }

  Widget _buildTerminalCard() {
    return Card(
      margin: const EdgeInsets.fromLTRB(12, 0, 12, 12),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.terminal, size: 18),
                const SizedBox(width: 8),
                const Text('Terminal',
                    style: TextStyle(
                        fontSize: 14, fontWeight: FontWeight.bold)),
                const Spacer(),
                TextButton(
                  onPressed: _clearLog,
                  child: const Text('Bersihkan'),
                ),
              ],
            ),
            Container(
              height: 220,
              width: double.infinity,
              padding: const EdgeInsets.all(8),
              decoration: BoxDecoration(
                color: Colors.black,
                borderRadius: BorderRadius.circular(6),
              ),
              child: _logs.isEmpty
                  ? const Align(
                      alignment: Alignment.topLeft,
                      child: Text(
                        'Menunggu aktivitas...',
                        style:
                            TextStyle(fontFamily: 'monospace', color: Colors.grey),
                      ),
                    )
                  : ListView.builder(
                      reverse: true,
                      itemCount: _logs.length,
                      itemBuilder: (context, index) => SelectableText(
                        _logs[_logs.length - 1 - index],
                        style: const TextStyle(
                            fontFamily: 'monospace',
                            fontSize: 12,
                            color: Colors.greenAccent),
                      ),
                    ),
            ),
          ],
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: SafeArea(
        child: SingleChildScrollView(
          child: Column(
            children: [
              _buildHeader(),
              _buildLoginCard(),
              _buildSearchCard(),
              _buildFlashSaleCard(),
              _buildMonitorCard(),
              _buildProductCard(),
              _buildTerminalCard(),
            ],
          ),
        ),
      ),
    );
  }
}