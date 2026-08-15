import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:shopee/main.dart';

void main() {
  testWidgets('shows cookie login and URL input on launch', (WidgetTester tester) async {
    await tester.pumpWidget(const ShopeeApp());

    expect(find.text('Login dengan Cookies'), findsOneWidget);
    expect(find.text('Cari Produk'), findsOneWidget);
    expect(find.text('Cek URL Produk'), findsOneWidget);
    expect(find.text('Masuk'), findsOneWidget);
    // cookie, URL produk, varian, kata kunci, harga maksimal monitor
    expect(find.byType(TextField), findsNWidgets(5));
  });
}