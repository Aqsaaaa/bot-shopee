import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;

const _kChromeUA =
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/120.0.0.0 Safari/537.36';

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

class HomePage extends StatefulWidget {
  const HomePage({super.key});

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  final TextEditingController _cookieController = TextEditingController();
  final TextEditingController _urlController = TextEditingController();
  final TextEditingController _selVarianController = TextEditingController();

  String? _username;
  String? _loginInfo;
  String? _productResult;
  String? _buyInfo;
  bool _loggingIn = false;
  bool _checkingProduct = false;
  bool _buying = false;
  bool _headful = false;

  String _cookies = '';

  final List<String> _logs = [];

  @override
  void dispose() {
    _cookieController.dispose();
    _urlController.dispose();
    _selVarianController.dispose();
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
              _buildProductCard(),
              _buildTerminalCard(),
            ],
          ),
        ),
      ),
    );
  }
}