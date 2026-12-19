# Clan of Brothers Discord Bot — Rust

بوت مجتمع Discord مكتوب بالكامل بلغة **Rust** مع SQLite، نقطة التشغيل هي الملف التنفيذي `clan-brothers-bot` من مستودع `rust-bot/`. لا يوجد أي كود Python في هذا المستودع — تم حذفه بالكامل بعد اكتمال النقل (2026-12-18).

> **تنبيه تشغيل:** لا تنفّذ أوامر الإعداد/المسح/التحديث على سيرفر إنتاجي دون مراجعة المعاينة والصلاحيات والأثر. الاختبارات لا تشغّل بوتًا ولا ترسل أي طلب إلى Discord.

## التغيير في صيغة النشر (Python → Rust)

استضافة البوت كانت تشغّل `python main.py`. بعد النقل، صيغة التشغيل على نفس الموقع:

| قبل (Python) | بعد (Rust) |
|---|---|
| `python main.py` | `./rust-bot/target/release/clan-brothers-bot` (أو عبر الـ Dockerfile) |
| متطلبات `requirements.txt` | `cargo build --release` مرة واحدة |
| `main.py` مشرف إعادة التشغيل | المشرف مدمج داخل الملف التنفيذي (تراجع أسي 5→60 ث، تصفير بعد 5 دقائق استقرار) |

البناء محليًا أو على الاستضافة:

```bash
cd rust-bot
cargo build --release
# الملف الناتج: target/release/clan-brothers-bot
```

أو عبر Docker (مستوى الاستضافة يدعم منفذًا عامًا واحدًا):

```bash
docker build -t clan-of-brothers .
docker run --env-file .env -v cb-data:/app clan-of-brothers
```

## لوحة تحكم المسؤول عبر الويب (Web Admin Panel)

لوحة تحكم مدمجة داخل الملف التنفيذي نفسه (axum) تعمل على منفذ الاستضافة العام الواحد — بدون استضافة ثانية وبدون وكيل عكسي. تشغّل فقط عند توفّر المفتاح والمنفذ معًا، وإلا تبقى معطّلة تمامًا (صفر سطح هجوم).

**التفعيل على الاستضافة:**

| المتغيّر | القيمة |
|---|---|
| `ADMIN_PANEL_KEY` | مفتاح عشوائي طويل (≥ 24 حرفًا) — تغييره يُنهي كل الجلسات فورًا |
| `PORT` | منفذ الاستضافة العام (يُقرأ تلقائيًا؛ بديل: `SERVER_PORT` أو `PANEL_PORT`) |

**الأقسام (كل خدمة تشغّلها البوت لها صفحة):** الرئيسية Overview، الأعضاء Members، الإشراف Moderation، التذاكر Tickets، الاقتصاد Economy، الاجتماعي Social، الغرف Rooms، المتجر Shop، المحتوى Content، المجتمع Community، المبدعين Streamers، النظام System (نبضات المهام الخلفية، سجل الترحيلات، مفاتيح التشغيل، تدقيق المصالحة).

**الحماية:** مقارنة المفتاح بزمن ثابت، جلسات موقّعة HMAC-SHA256 (8 ساعات، `HttpOnly`/`SameSite=Lax`/`Secure`)، توكن CSRF لكل جلسة في كل نموذج POST، قفل تجربة الدخول لكل IP (5 محاولات/10 دقائق ← إغلاق 15 دقيقة)، ترويسات أمان (CSP/DENY/nosniff/no-store)، بلا أي أصول خارجية. الإجراء الحساس الوحيد المتاح عبر الويب في هذه النسخة هو مسح تحذير (بمعرّف محدود بالسيرفر وسجل مدقّق)؛ باقي الإجراءات الحساسة (`/wipe`، `/db_backup`، `/update`) تبقى من داخل الديسكورد عبر أوامر المسؤول.

## متطلبات التشغيل

- Rust 1.100.1 مثبّت بالقفل في `rust-bot/rust-toolchain.toml`.
- SQLite مضمّنة في الملف التنفيذي (rusqlite bundled) — لا حاجة لخدمة قاعدة بيانات خارجية.
- الأسرار في بيئة التشغيل فقط (`DISCORD_TOKEN` أو `BOT_TOKEN`، `OWNER_IDS`) — راجع `.env.example`.
- `DB_FILE` على مساحة تخزين دائمة؛ فقدان SQLite يعني فقد بيانات البوت.
- لا تشغّل نسختين بإنتاج على التوكن نفسه؛ قفل النسخة الواحدة `.cb_instance.lock` يمنع التوازي داخل نفس المجلد.

## توافق قاعدة البيانات

مخطط SQLite محفوظ كما هو حرفيًا: `rust-bot/storage/baseline_schema.sql` مولّد 1:1 من قاعدة الإنتاج، وملفات `rust-bot/migrations/phase*.sql` الـ19 تُطبَّق ببروتوكول سجل `schema_migrations` وبصمات sha256 مطابقة بايت-ببايت لحسابات Python (`cargo test checksum_parity` يتحقق من ذلك). لا يحتاج النقل أي تحويل بيانات.

## بوابات الجودة (CI)

تُقفل GitHub Actions على كل push/PR إلى `main`:

```bash
cd rust-bot
cargo fmt --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
```

## خريطة المستودع

- `rust-bot/crates/domain/`: الثوابت الحرفية (أسماء الرتب والقنوات واللوحات)، رياضيات XP والترقية، محرك BiDi العربي (UAX #9)، فلتر الألفاظ والروابط، سياسات الغرف — **بدون** Discord ولا SQLite.
- `rust-bot/crates/storage-sqlite/`: اتصال WAL بنفس PRAGMAs، مخطط الأساس، مُشغّل الترحيلات بسجل البصمات، والمستودعات النوعية (XP/اليوميات/الهدايا/الغرف/التذاكر/المتجر/العمليات).
- `rust-bot/crates/discord-adapter/`: إعدادات الأسرار (SecretString) وبوابة الـintents — الوحيدة التي تعتمد serenity خارج bot-app.
- `rust-bot/crates/integrations/`: سياسة الجلب الآمن (قائمة مضيفين، HTTPS فقط، سقف 512 KiB، بدون redirects).
- `rust-bot/crates/bot-app/`: نقطة التشغيل — المشرف، الأحداث، الأوامر (كل المجالات)، المهام الدورية، القفل، التسجيل.
- `rust-bot/storage/baseline_schema.sql` + `rust-bot/migrations/`: عقد توافق المخطط (مولّد من قاعدة الإنتاج).
- `assets/`: الموارد المرئية والخطوط التي يشير إليها الكود.
- `docs/`: خطة إعادة التصميم وخطة النقل (مرجع تاريخي معتمد).

## حدود النشر والبيانات

- النسخ الاحتياطي (`/db_backup`) مؤقت فقط: snapshot عبر SQLite backup API إلى مجلد temp خارج ملفات البوت، يُحذف فورًا بعد الإرسال — لا يخزّن أي شيء على القرص (قرار المالك).
- الأعلام الافتراضية المعطلة تبقى معطلة (`AUTO_MIGRATIONS_ENABLED=0`، `LFG_NOTIFICATIONS_ENABLED=0`، إلخ) — راجع `.env.example`.
- لا proxy ولا tunnel؛ منفذ عام واحد كما تسمح به سياسة الاستضافة.
- تغييرات Discord الفعلية تتطلب مسار نشر وموافقة منفصلين.
