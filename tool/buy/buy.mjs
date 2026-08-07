import { execSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import fs from 'node:fs';
import puppeteer from 'puppeteer-core';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const args = process.argv.slice(2);
const val = (name) => {
  const i = args.indexOf(name);
  return i >= 0 ? args[i + 1] : undefined;
};
const cookieStr = val('--cookies') ?? '';
const url = val('--url') ?? '';
const headed = args.includes('--headed');
const selWarna = val('--sel-warna') ?? '';
const selUkuran = val('--sel-ukuran') ?? '';
const customSels = [
  ...(selWarna ? [['Varian', selWarna]] : []),
  ...(selUkuran ? [['Ukuran', selUkuran]] : []),
];

const log = (m) => console.log(`[buy] ${m}`);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function findChrome() {
  for (const c of [
    'google-chrome',
    'google-chrome-stable',
    'chromium',
    'chromium-browser',
  ]) {
    try {
      const out = execSync(`which ${c}`, { stdio: 'pipe' }).toString().trim();
      if (out) return out;
    } catch (_) {}
  }
  return null;
}

function parseCookies(str) {
  return str
    .split(';')
    .map((s) => s.trim())
    .filter(Boolean)
    .map((pair) => {
      const eq = pair.indexOf('=');
      const name = eq >= 0 ? pair.slice(0, eq).trim() : pair.trim();
      const value = eq >= 0 ? pair.slice(eq + 1).trim() : '';
      return { name, value, domain: '.shopee.co.id', path: '/' };
    });
}

const BUTTON_LABELS = ['Beli Dengan Voucher', 'Beli Sekarang', 'Buy Now'];

// Suntikkan observer sejak dokumen baru dimuat: begitu tombol beli muncul &
// sudah aktif, langsung klik — tanpa menunggu load penuh / polling lama.
async function injectInstantClick(page) {
  await page.evaluateOnNewDocument(
    (labels, sels) => {
      const firedKey = '__shopeeBuyFired';
      window[firedKey] = null;
      window.__shopeeVariantPicked = 0;
      window.__shopeeCustomPicked = [];
      const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();

    // Visibilitas murni berbasis CSS: penting — elemen di dalam modal
    // Shopee berposisi fixed sehingga offsetParent === null dan TIDAK boleh
    // dianggap tak terlihat (itu yang dulu bikin varian modal tak ke-deteksi).
    const visible = (el) => {
      if (!el || !el.isConnected) return false;
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
      const st = getComputedStyle(el);
      if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0')
        return false;
      return (
        el.getAttribute('aria-disabled') !== 'true' && !el.disabled
      );
    };

    // Varian: cari opsi item yang "daun" (bukan container) pada grup
    // warna/ukuran/dsb, baik inline maupun di dalam modal.
    const OPT_SEL =
      '[role="radio"], [role="option"], [aria-checked], [data-testid*="variant"],' +
      ' [class*="variation-item"], [class*="attribute-item"], [class*="option-item"],' +
      ' [class*="option__item"], [class*="color-item"], [class*="colour-item"],' +
      ' [class*="size-item"], [class*="variant-item"],' +
      ' button[class*="selection-box"]';
    const isSelected = (el) => {
      const c = String(el.className || '');
      // Shopee: button.selection-box-selected / .selection-box-unselected.
      // Hati-hati: "unselected" mengandung "selected", jadi bedakan oleh "-".
      if (/(^|[\s_-])(selected|active|checked|on)(\s|$|[\s_-])/i.test(c)) return true;
      return (
        el.getAttribute('aria-checked') === 'true' ||
        el.getAttribute('aria-pressed') === 'true'
      );
    };
    const variantGroup = (el) =>
      el.closest(
        '[class*="variation"], [class*="variant"], [class*="attribute"],' +
          ' [class*="option"]',
      ) || el.parentElement; // baris opsi (flex) = satu grup di Shopee

    // Pilih otomatis opsi pertama dari tiap grup varian (warna/ukuran/etc).
    // Pilih otomatis opsi pertama dari tiap grup varian (warna/ukuran/etc).
    const selectVariants = () => {
      const groups = new Set();
      let picked = 0;
      for (const el of document.querySelectorAll(OPT_SEL)) {
        if (!visible(el)) continue;
        if (isSelected(el)) continue;
        // lewati "container" yang punya opsi lain di dalamnya
        if (el.querySelector(OPT_SEL)) continue;
        const group = variantGroup(el);
        if (!group || groups.has(group)) continue;
        groups.add(group);
        el.click();
        picked++;
      }
      return picked;
    };

    // Berapa grup varian yang terlihat tapi BELUM ada opsi terpilih?
    // (bukan jumlah opsi: cukup 1 pilihan per grup untuk bisa beli)
    const pendingVariants = () => {
      const groups = new Map();
      for (const el of document.querySelectorAll(OPT_SEL)) {
        const g = variantGroup(el);
        if (!g) continue;
        const e = groups.get(g) || { sel: false, any: false };
        e.sel = e.sel || isSelected(el);
        e.any = e.any || visible(el);
        groups.set(g, e);
      }
      let p = 0;
      for (const e of groups.values()) if (!e.sel && e.any) p++;
      return p;
    };

    // Cadangan berbasis TEKS (tidak peduli nama class): cari header label
    // varian ("Warna", "Ukuran", "Varian", dst) lalu klik opsi pertama yang
    // berbentuk "chip" (kursor pointer, teks pendek) di dalam seksi itu.
    const VAR_PAT_RE =
      /^\s*(varian|variasi|warna|colour|color|ukuran|size|model|tipe|jenis|konfigurasi|pilihan|bahan|material|ram|memori|prosesor|rasa|paket|bundel)\b/i;
    const scanByLabel = () => {
      const found = [];
      const seenSections = new Set();
      const heads = Array.from(
        document.querySelectorAll(
          'div,section,label,legend,li,h1,h2,h3,h4,h5,h6',
        ),
      ).filter((el) => {
        if (!visible(el)) return false;
        const t = norm(el.textContent || '');
        return t && t.length <= 22 && VAR_PAT_RE.test(t);
      });
      for (const h of heads) {
        const section =
          h.closest(
            '[class*="variation"], [class*="variant"], [class*="attribute"],' +
              ' [class*="option"]',
          ) ||
          h.parentElement ||
          h;
        if (seenSections.has(section)) continue;
        const opts = Array.from(
          section.querySelectorAll('div,span,label,li,button'),
        ).filter((el) => {
          if (el === h || el.parentElement === h) return false;
          if (!visible(el)) return false;
          // "daun" saja: yang masih membungkus elemen lain = container
          if (el.querySelector('div,span,li,label,button')) return false;
          const st = getComputedStyle(el);
          const pCursor = el.parentElement
            ? getComputedStyle(el.parentElement).cursor
            : '';
          if (st.cursor !== 'pointer' && pCursor !== 'pointer' && el.tagName !== 'BUTTON')
            return false;
          const t = norm(el.textContent || '');
          if (!t || t.length > 24) return false;
          if (/active|selected|checked|--on|-on|is-on|is-select/i.test(String(el.className || '')))
            return false;
          if (/^(beli|lihat semua|tambahkan|tambah|keranjang|langganan|ulasan|pertanyaan)/i.test(t))
            return false;
          return true;
        });
        if (opts.length) {
          found.push(opts[0]);
          seenSections.add(section);
        }
      }
      return found;
    };

    // Tekan tombol konfirmasi modal varian kalau sedang terbuka.
    const confirmModal = () => {
      let clicked = 0;
      for (const b of document.querySelectorAll(
        '[role="dialog"] button, [class*="modal"] button, [class*="sheet"] button',
      )) {
        if (!visible(b)) continue;
        if (/^(beli|konfirmasi|pilih|ok|simpan|lanjutkan|terapkan)$/i.test(norm(b.innerText))) {
          b.click();
          window[firedKey] = norm(b.innerText);
          window.__shopeeBuyText = norm(b.innerText);
          clicked++;
        }
      }
      return clicked;
    };

    const tryClick = () => {
      // 0) opsi varian manual dari pengguna (mis. satu warna + satu ukuran):
      //    klik masing-masing sekali sesuai selector CSS yang mereka tempel.
      for (const [name, val] of sels) {
        if (window.__shopeeCustomPicked.includes(name)) continue;
        const v = String(val || '').trim();
        if (!v) continue;
        let el = null;
        if (/[#>\[\]:]/.test(v)) {
          // terlihat seperti CSS selector → pakai querySelector
          try {
            el = document.querySelector(v);
          } catch (_) {}
        } else {
          // teks biasa → cocokkan aria-label tombol opsi varian
          el =
            [...document.querySelectorAll('button[class*="selection-box"]')].find(
              (b) => b.getAttribute('aria-label') === v,
            ) || null;
        }
        if (!el || !visible(el)) continue;
        if (isSelected(el)) {
          window.__shopeeCustomPicked.push(name);
          continue;
        }
        el.scrollIntoView({ block: 'center', behavior: 'instant' });
        el.click();
        window.__shopeeCustomPicked.push(name);
        window.__shopeeVariantPicked += 1;
        window.__shopeeCustomLabels = window.__shopeeCustomLabels || [];
        window.__shopeeCustomLabels.push(
          `${name}: ${el.getAttribute('aria-label') || norm(el.innerText) || v}`,
        );
      }
      // 1) coba via class; kalau nihil, coba via teks label.
      let picked = selectVariants();
      const labelMatches = scanByLabel();
      let labelLeft = labelMatches.length;
      if (picked === 0 && labelMatches.length) {
        labelMatches[0].click();
        picked = 1;
        labelLeft -= 1;
      }
      if (picked > 0) window.__shopeeVariantPicked += picked;
      // 2) penjaga: jangan klik "beli" selama masih ada varian belum terpilih
      //    (ini penyebab toast "Silakan pilih varian terlebih dahulu").
      if (pendingVariants() + labelLeft > 0) {
        confirmModal();
        return;
      }
      // 3) kalau beli sudah pernah diklik (buka modal varian), tunggu saja.
      if (window[firedKey]) {
        confirmModal();
        return;
      }
      // 4) klik tombol beli.
      const els = Array.from(document.querySelectorAll('button,a,[role="button"]'));
      for (const label of labels) {
        const el = els.find((c) => visible(c) && norm(c.innerText).includes(label));
        if (el) {
          el.scrollIntoView({ block: 'center', behavior: 'instant' });
          el.click();
          window[firedKey] = label;
          // simpan info tombol buat laporan
          window.__shopeeBuyText = norm(el.innerText);
          return;
        }
      }
      confirmModal();
    };

    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', tryClick);
    } else {
      tryClick();
    }
    new MutationObserver(tryClick).observe(document.documentElement, {
      childList: true,
      subtree: true,
    });
    setInterval(tryClick, 400);
    },
    BUTTON_LABELS,
    customSels,
  );
}

async function findAndClickBuy(page) {
  return page.evaluate((labels) => {
    const visible = (el) => {
      if (!el || !el.isConnected) return false;
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
      const st = getComputedStyle(el);
      if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0')
        return false;
      return el.getAttribute('aria-disabled') !== 'true' && !el.disabled;
    };
    const els = Array.from(
      document.querySelectorAll('button, a, [role="button"]'),
    ).filter(visible);
    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
    for (const label of labels) {
      const el = els.find((c) => norm(c.innerText).includes(label));
      if (el) {
        el.scrollIntoView({ block: 'center', behavior: 'instant' });
        el.click();
        return { clicked: true, label, text: norm(el.innerText) };
      }
    }
    return { clicked: false, label: null, text: null };
  }, BUTTON_LABELS);
}

function done(obj) {
  console.log(JSON.stringify(obj));
}

(async () => {
  if (!cookieStr) {
    done({ ok: false, error: 'Cookies kosong. Login dulu di aplikasi.' });
    process.exit(0);
  }
  if (!url) {
    done({ ok: false, error: 'URL produk kosong.' });
    process.exit(0);
  }
  const chromePath = findChrome();
  if (!chromePath) {
    done({ ok: false, error: 'Google Chrome tidak ditemukan di sistem.' });
    process.exit(0);
  }

  log(`Meluncurkan Chrome ${headed ? '(window)' : 'headless (tanpa jendela)'}`);
  let browser;
  try {
    browser = await puppeteer.launch({
      executablePath: chromePath,
      headless: !headed,
      args: ['--no-sandbox', '--disable-infobars', '--disable-dev-shm-usage'],
    });
  } catch (e) {
    done({ ok: false, error: `Gagal meluncurkan Chrome: ${e}` });
    process.exit(0);
  }

  const page = await browser.newPage();
  await page.setViewport({ width: 1280, height: 900 });
  try {
    await page.setCookie(...parseCookies(cookieStr));
  } catch (_) {
    // izinkan misal domain tak cocok (alur pengujian mock)
  }
  log('Cookie sesi disuntikkan');
  await injectInstantClick(page);
  log('Observer klik-instan disuntikkan — tombol diklik begitu muncul');

  log(`Membuka halaman: ${url}`);
  try {
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60000 });
  } catch (e) {
    log('halaman masih dimuat — observer tetap memantau');
  }

  // Tunggu hasil klik instan (observer), maks ~15 detik.
  log('Menunggu klik otomatis...');
  let firedLabel = null;
  const started = Date.now();
  while (Date.now() - started < 15000) {
    firedLabel = await page.evaluate(() => window.__shopeeBuyFired ?? null);
    if (firedLabel) break;
    await sleep(400);
  }

  let res = { clicked: false, label: firedLabel, text: null };
  if (firedLabel) {
    res.clicked = true;
    res.text = await page.evaluate(() => window.__shopeeBuyText ?? null);
    log(`✓ Klik instan terpicu: "${firedLabel}"`);
  } else {
    // Rust: fallback cari & klik manual
    log('Observer belum memicu — fallback klik manual');
    while (Date.now() - started < 20000) {
      res = await findAndClickBuy(page);
      if (res.clicked) break;
      await sleep(500);
    }
    if (res.clicked) log(`✓ Fallback klik: "${res.label}"`);
  }

  const captcha = await page.evaluate(
    () =>
      document.querySelector(
        '#captcha, [id*="captcha"], iframe[src*="captcha"]',
      ) !== null || /\/verify\//i.test(location.href),
  );

  if (captcha) log('CAPTCHA/verifikasi terdeteksi oleh Shopee');

  await sleep(2500);

  const checkout = await page.evaluate(
    () =>
      /\/checkout\//i.test(location.href) ||
      document.querySelector('input[name="receiver_name"]') !== null,
  );
  log(checkout ? 'Checkout terbuka ✓' : 'Belum berada di halaman checkout');

const variantsPicked = await page.evaluate(
    () => window.__shopeeVariantPicked ?? 0,
  );
  if (variantsPicked > 0)
    log(`✓ ${variantsPicked} opsi varian dipilih otomatis`);
  else {
    // Diagnostik: kalau ada elemen mirip varian tapi tak satupun terpilih,
    // cetak class aslinya supaya bisa menyesuaikan selector berikutnya.
    const classes = await page.evaluate(() => {
      const out = new Set();
      document
        .querySelectorAll(
          '[class*="variation"], [class*="variant"], [class*="attribute"],' +
            ' [class*="option"], [class*="colour"], [class*="color-item"],' +
            ' [class*="size"], button[class*="selection-box"]',
        )
        .forEach((el) => {
          const c = String(el.className || '');
          const hit = c.split(/\s+/).find((x) =>
            /variation|variant|option|attribute|colour|color|size|selection-box/i.test(x),
          );
          if (hit) out.add(`${el.tagName.toLowerCase()}.${hit}`);
        });
      return [...out].slice(0, 15);
    });
    if (classes.length) {
      log('⚠ Ada elemen varian di halaman tapi tidak terpilih:');
      for (const c of classes) log(`   ${c}`);
    }
  }

  const customLabels = await page.evaluate(
    () => window.__shopeeCustomLabels ?? [],
  );
  for (const l of customLabels) log(`✓ Varian (manual): ${l}`);

  // Kalau gagal memilih varian (dan belum checkout), simpan HTML + screenshot
  // produk asli supaya script bisa disesuaikan ke DOM Shopee yang sebenarnya.
  if (variantsPicked === 0 && !checkout) {
    try {
      const dumpHtml = path.join(__dirname, 'variant_dump.html');
      const dumpPng = path.join(__dirname, 'variant_dump.png');
      fs.writeFileSync(dumpHtml, await page.content());
      await page.screenshot({ path: dumpPng, fullPage: false });
      log(`📁 DOM & tangkapan layar tersimpan:`);
      log(`   ${dumpHtml}`);
      log(`   ${dumpPng}`);
    } catch (_) {}
  }

  done({
    ok: true,
    clicked: res.clicked,
    clickedLabel: res.label,
    buttonText: res.text,
    variantsPicked,
    checkout,
    captcha,
    url: page.url(),
    note: res.clicked
      ? checkout
        ? 'Tombol diklik — halaman checkout terbuka.'
        : 'Tombol diklik, halaman berikut masih dimuat.'
      : captcha
        ? 'Shopee meminta verifikasi — centang "Tampilkan Chrome" lalu coba lagi.'
        : 'Tombol beli tidak ditemukan. Cek URL/Varian produk.',
  });

  try {
    await browser.close();
  } catch (_) {}
  process.exit(0);
})();