# دليل تشغيل Staging واختباره

**الغرض:** التحقق من نسخة منفصلة قبل التفكير في الإنتاج. هذا الدليل ليس موافقةً على production migration أو تشغيل ميزة معطّلة هناك. لا تستخدم توكن الإنتاج أو قاعدة إنتاج أو قنوات/رتب إنتاجية، ولا تنقل نسخة الاختبار إلى الإنتاج تلقائيًا.

## 1. عزل بيئة الاختبار

قبل التشغيل، جهّز تطبيق Discord تجريبيًا مستقلًا، وسيرفرًا تجريبيًا لا يحتوي أعضاء أو موارد إنتاج، وحساب مالك للاختبار، ومجلد بيانات دائمًا خاصًا بـStaging. أنشئ مجلد SQLite واضبط ملكيته وصلاحياته للمالك فقط (مثل `mkdir -p /srv/clan-staging/data && chmod 700 /srv/clan-staging /srv/clan-staging/data`). ادعُ بوت الاختبار إلى ذلك السيرفر وحده، ولا تشغّل نسختين من البوت على قاعدة البيانات نفسها. خذ قائمة بالرتب والقنوات والصلاحيات الحالية لتسهيل المقارنة والاسترجاع.

أنشئ `.env` غير متعقّب داخل مجلد النسخة، واجعل صلاحياته للمالك فقط (`chmod 600 .env`). استخدم القيم التالية بصيغة placeholders محلية — لا تضع توكنًا حقيقيًا في المستودع أو التذاكر أو السجل:

```dotenv
DISCORD_TOKEN=<TOKEN_FOR_SEPARATE_STAGING_BOT>
OWNER_IDS=<STAGING_OPERATOR_ID>
PRIMARY_GUILD_ID=<STAGING_GUILD_ID>
GUILD_ID=<STAGING_GUILD_ID>
STRICT_GUILD_LOCK=1
ALLOWED_GUILD_IDS=<STAGING_GUILD_ID>
DB_FILE=/srv/clan-staging/data/staging.sqlite
BOT_TIMEZONE=Africa/Cairo
CB_SINGLE_PROCESS=0
BACKUP_ENABLED=0
PURGE_EXPIRED_ENABLED=0
AUTO_MIGRATIONS_ENABLED=0
BACKUP_DIR=/srv/clan-staging/backups
BACKUP_KEEP=2
BACKUP_MAX_BYTES=8388608
BACKUP_TOTAL_MAX_BYTES=20971520
LOG_FILE=/srv/clan-staging/.runtime/bot.log
LOG_MAX_BYTES=2097152
STREAMER_AUTO_ARCHIVE_ENABLED=0
LEGACY_CHANNEL_CLEANUP_ENABLED=0

# إبقاء كل المفاتيح الاختيارية متوقفة عند الإقلاع الأول
CONTENT_AUTOPUBLISH_ENABLED=0
MEMBER_CONTENT_NOTIFICATIONS_ENABLED=0
GAME_ROOM_RESERVATIONS_ENABLED=0
LFG_NOTIFICATIONS_ENABLED=0
GAME_ROOM_CLEANUP_ENABLED=0
GAME_ROOM_CLEANUP_GRACE_SECONDS=300
```

`DISCORD_TOKEN` هو توكن بوت الاختبار، و`OWNER_IDS` قائمة IDs موجبة مفصولة بفواصل. يجب أن يطابق `PRIMARY_GUILD_ID` و`GUILD_ID` سيرفر الاختبار؛ القفل الصارم مطلوب. `DB_FILE` مسار مطلق منفصل عن أي قاعدة أخرى. لا تضبط `AUTO_UPDATE_TOKEN` أو `GH_TOKEN` أو `GIT_TOKEN` في هذا الاختبار؛ مبدّل التحديث الذاتي `_AUTO_UPDATER_ENABLED` مغلق في الكود أيضًا. `AUTO_MIGRATIONS_ENABLED=0` افتراضيًا ولا يُفتح على Staging أو الإنتاج ضمن هذا الدليل. في تجربة SQLite صناعية مستقلة فقط، يختبر `AUTO_MIGRATIONS_ENABLED=1` المسار الكامل بعد snapshot؛ الملف الموجود يُنسخ سريعًا إلى `BACKUP_DIR` قبل أي bootstrap أو migration، وأي فشل/كائن غير مسجل/انحراف checksum يوقف الإقلاع. مفاتيح `STREAMER_AUTO_ARCHIVE_ENABLED` و`LEGACY_CHANNEL_CLEANUP_ENABLED` موجودة لكنها تبقى `0` هنا لأنهما قد ينقلان/يحذفان موارد Discord. نشر الألعاب المجانية القديم يبقى مغلقًا برمجيًا.

## 2. تحقق الإقلاع والإصدارات

المتطلبات التشغيلية موجودة في `requirements.txt`. يتطلب Pillow 13 Python 3.11 أو أحدث؛ وتُظهر metadata الخاصة بـ`discord.py==2.7.1` أنها تضيف `audioop-lts` تلقائيًا عند Python 3.13+. الاختبار المحلي لهذا التغيير على Python 3.11.2. يقترح README Python 3.12 للاستضافة، لكن نسخة مضيف الاستضافة الفعلية لم تُقرأ من هذا المستودع؛ سجّل `python --version` من لوحة/سجل المضيف قبل Staging وتحقق من نجاح تثبيت المتطلبات على تلك النسخة.

في بيئة محلية/حاوية منفصلة، ثبّت أدوات التطوير والاختبار:

```bash
python -m pip install -r requirements-dev.txt
python -m pip check
python --version
python -c "import config; config.validate_startup(); print('startup identities: valid')"
python -W default -c "import discord; print('discord.py', discord.__version__)"
```

لا يطبع أمر الإعداد التوكن. `start_bot()` يرفض الاتصال إذا غاب التوكن، و`validate_startup()` يرفض غياب `OWNER_IDS` أو غياب `PRIMARY_GUILD_ID` مع القفل الصارم. تحذير `audioop` على Python 3.11/3.12 هو `DeprecationWarning` من مسار الصوت في discord.py وليس خطأ استيراد أو عطل إقلاع افتراضيًا. يستثني `pytest.ini` هذا التحذير المحدد وحده من تقرير الاختبارات ولا يخفي غيره؛ لا تحوّل تحذيرات Python إلى أخطاء في إعداد الاستضافة دون اختبار. نطاق event loop لـpytest-asyncio مضبوط في الملف نفسه؛ pytest وpytest-asyncio وRuff أدوات تطوير فقط وليست متطلبات تشغيل.

قبل أي Discord حي، شغّل الفحوص المحلية في بيئة بلا شبكة وبـSQLite صناعية صريحة:

```bash
TEST_DIR="$(mktemp -d /tmp/clan-staging-tests.XXXXXX)"
env DISCORD_TOKEN= BOT_TOKEN= AUTO_UPDATE_TOKEN= GH_TOKEN= GIT_TOKEN= \
  AUTO_MIGRATIONS_ENABLED=0 OWNER_IDS= PRIMARY_GUILD_ID= GUILD_ID= STRICT_GUILD_LOCK=1 \
  CONTENT_AUTOPUBLISH_ENABLED=0 GAME_ROOM_RESERVATIONS_ENABLED=0 \
  LFG_NOTIFICATIONS_ENABLED=0 GAME_ROOM_CLEANUP_ENABLED=0 \
  DB_FILE="$TEST_DIR/import.sqlite" \
  python -m pytest -q -p no:cacheprovider
ruff check .
```

الاختبارات تهيئ قواعد اصطناعية وقد تستعمل subprocess؛ لا تشغّلها في مجلد إنتاج أو مع `DB_FILE` إنتاجي. الأمر يفرض مسارًا مؤقتًا ويمسح أي توكن/معرّفات اختيارية من بيئة الاختبار بدل أن يلتقطها من `.env`؛ شغّله داخل حاوية/بيئة بلا شبكة كما هو موصى أعلاه.

## 3. النسخة الاحتياطية وتجربة الترحيلات

ملف الإعداد أعلاه يترك `BACKUP_ENABLED=0` و`PURGE_EXPIRED_ENABLED=0`؛ لذلك لا تبدأ أي من المهمتين. النسخ لا يشغّل `purge_expired` ولا يحذف سجلات المصدر. تفعيل النسخ في اختبار منفصل يحتاج تحديد هل التخزين سيحتوي plaintext أم مفتاحًا مشفرًا والتحقق من استعادة ملف جديد؛ عند غياب `BACKUP_ENCRYPTION_KEY` تكون النسخة محلية غير مشفّرة. التشفير يحتاج `requirements-backup.txt` ومفتاحًا صالحًا بطول 64 خانة hex. لا يوجد رفع خارجي أو إثبات استعادة تلقائي. لا تفعّلها بهذا الـrunbook الأساسي.

`PURGE_EXPIRED_ENABLED=1` مهمة منفصلة قد تحذف سجلات منتهية؛ لا تضبطها لاختبار النسخ ولا تفعّلها دون مراجعة مستقلة لما ستُحذفه. `CB_SINGLE_PROCESS=1` يشغّل البوت مباشرة دون مشرف فرعي، بشرط بقاء auto-updater معطّلًا والاعتماد على إعادة تشغيل المضيف بعد الخروج. قد يناسب حدود الذاكرة الضيقة، لكنه لا يضمن بقاء كامل البوت تحت 256 MiB ولم يُختبر على Bothosting حيًا.

نفّذ بقية الخطوات على قاعدة Staging فقط، وبعد إيقاف نسخة Staging التي تكتب إليها. لا تحذف القاعدة الأصلية أو أي نسخة احتياطية. أداة النسخ المشفرة للـCLI اختيارية/تجريبية ومحدودة بقاعدة حجمها 64 MiB؛ إذا تجاوزتها أو أخفقت، توقف واستخدم إجراء نسخ احتياطي معتمدًا بدل التجاوز.

أنشئ مفتاحًا منفصلًا خارج المستودع، واحفظه في مخزن أسرار/نسخ احتياطي مختلف عن ملف النسخة المشفرة. يتطلب `keygen` مسارًا جديدًا غير موجود ولا يستبدل ملفًا؛ إذا كان المسار موجودًا فتوقف واختر مسارًا جديدًا بعد مراجعة الملكية:

```bash
python -m pip install -r requirements-backup.txt
umask 077
mkdir -p /secure/staging-keys /secure/staging-backups /srv/clan-staging/data /srv/clan-staging/restore
chmod 700 /secure/staging-keys /secure/staging-backups /srv/clan-staging /srv/clan-staging/data /srv/clan-staging/restore
python backup_cli.py keygen --key /secure/staging-keys/pr91.key
python backup_cli.py backup --database /srv/clan-staging/data/staging.sqlite \
  --output /secure/staging-backups/pr91-staging.enc --key /secure/staging-keys/pr91.key
python backup_cli.py verify --backup /secure/staging-backups/pr91-staging.enc \
  --key /secure/staging-keys/pr91.key
python backup_cli.py restore --backup /secure/staging-backups/pr91-staging.enc \
  --output /srv/clan-staging/restore/pr91-copy.sqlite --key /secure/staging-keys/pr91.key
```

الاستعادة تنشئ ملف SQLite plaintext جديدًا؛ لا تستخدم مسار القاعدة الأصلية ولا ملفًا موجودًا. احمِ مجلد الاستعادة، ولا ترفعه أو تتركه في المستودع. افحص الملف المستعاد، ثم اطلب مقارنة مخطط مقترحات الترحيل وتمرين rehearsal:

```bash
python - <<'PY'
import sqlite3
import migration_readiness
import migration_rehearsal

path = '/srv/clan-staging/restore/pr91-copy.sqlite'
print('migration files:', migration_readiness.validate_migration_inventory())
print('readiness:', migration_readiness.inspect(path))
with sqlite3.connect(path) as db:
    print('source integrity:', db.execute('PRAGMA integrity_check').fetchall())
print('in-memory rehearsal:', migration_rehearsal.rehearse(path))
PY
```

المخرجات لا تتضمن بيانات صفوف. أوقف الاختبار واطلب مراجعة يدوية إذا ظهر `review`, أو فشل integrity/rehearsal، أو كانت جداول `streamers` أو `streamer_channels` أو `streamer_platform_state` الأساسية غائبة/ناقصة. الـrehearsal يطبّق المقترحات على snapshot داخل الذاكرة فقط، ويتحقق من اكتمال الملفات والكائنات ثم `integrity_check`؛ لا يغيّر ملف النسخة ولا يوافق على تطبيق شيء.

اختبارات SQLite في المستودع تغطي تطبيق كل ملفات phase الموجودة (1–9 و11–16 و18–19) على مخطط تطبيق صناعي جديد، وتطبيقًا متدرجًا بعد phase9، مع `integrity_check` بعد كل ملف. اختبار startup يتحقق من سجل `schema_migrations` والـchecksums وidempotency والنسخة الاحتياطية السابقة لكل bootstrap/migration على ملف مؤقت فقط. لا يوجد phase10 أو phase17 في `migrations/`؛ الفهرس لا يخترع ملفًا مفقودًا. لا تطبق ملفات SQL يدويًا على قاعدة Staging أصلية كجزء من smoke test. مبدّل startup migration يبقى `0`؛ تفعيل المسار على قاعدة قائمة يحتاج مراجعة مستقلة للنسخة الاحتياطية وسجل الترحيلات وخطة الرجوع وموافقة منفصلة، والقاعدة ذات كائنات migration بلا ledger تتوقف للمراجعة بدل التخمين.

## 4. اختبارات Discord الحية — على سيرفر الاختبار فقط وبالترتيب

سجّل لكل خطوة: الوقت، commit، نسخة Python، القناة/المورد التجريبي، نتيجة متوقعة/فعلية، وأي خطأ. لا تنتقل للخطوة التالية إذا ظهر أثر غير متوقع أو نتيجة Discord/SQLite ملتبسة. كل ميزة اختيارية تبقى على `0` حتى موافقة مستقلة خاصة باختبار Staging، ثم تُعاد إلى `0` بعده.

1. **فحص الإقلاع والاتصال:** ابدأ بوت Staging وحده. تحقق من تسجيل الأوامر على `GUILD_ID` الاختباري، هوية التطبيق والسيرفر، عدم ظهور توكن أو أسرار في السجل، وعدم تشغيل مهام التحديث/التنظيف/النشر المعطلة.
2. **`/setup`:** على سيرفر تجريبي قابل لإعادة البناء، تحقق من الأدوار والفئات والقنوات والصلاحيات واللوحات. قارن العدد والأسماء بالصورة السابقة، وافحص عدم تكرار الموارد. نشر اللوحات الجديدة والتنظيف القديم لهما بوابات معطلة؛ لا تفتحها لتجاوز فشل الاختبار.
3. **`/update`:** ابدأ بـ`status` و`preview_schema` و`preview_structure` و`preview_gateway`. راجع أن المعاينات لا تغيّر Discord أو SQLite. اختبر نطاق كتابة محدد فقط بعد snapshot وموافقة اختبار؛ لا تستخدم `pending` أو `full_repair` على سيرفر حقيقي أو باعتبارهما معاينة.
4. **`/fixperms`:** التقط الصلاحيات قبل وبعد على السيرفر التجريبي، وتأكد من مستوى وصول الأعضاء والطاقم والبوت لكل قناة. هذا أمر إصلاح يغيّر الصلاحيات؛ لا تجربه على الإنتاج ولا على قناة مشتركة.
5. **`/control`:** تحقق من أن اللوحة خاصة ولا يفتحها إلا المالك المصرح، وأن الرفض لا يسرّب بيانات. راجع حالة كل مفتاح؛ لا تفعّل مفاتيح النشر أو الخدمة كتجربة افتراضية.
6. **`GAM_FREE_GAMES`:** تحقق من إنشاء/مطابقة القناة وكونها read-only للأعضاء وصلاحيات إرسال البوت. استخدم `/content_preview` للمعاينة دون نشر. نشر المهمة القديمة مغلق في الكود عبر `_LEGACY_FREE_GAME_PUBLISH_ENABLED=False`؛ لا تغيّر هذا الثابت. أي تجربة نشر تحتاج مسارًا مدعومًا وموافقة منفصلة على Staging، وإلا سجّل أن النشر التلقائي لم يُختبر.
7. **الأخبار والتفضيلات:** تحقق من القناة وصلاحيات القراءة/الإرسال، واستخدم `/news_preview` دون نشر. إعداد `content_settings` لكل مصدر يظل متوقفًا، و`CONTENT_AUTOPUBLISH_ENABLED=0`. افحص `/content_interest` مع حسابات اختبار فقط؛ اترك `MEMBER_CONTENT_NOTIFICATIONS_ENABLED=0` في الإقلاع الأول. لا تختبر DM إلا على Staging منفصل بعد اعتماد phase19، وباشتراك صريح من أعضاء اختبار موافقين، ثم تحقق من الإلغاء وقيود المعدل وعدم إعادة الإرسال عند نتيجة مجهولة. لا تفعّل المصدر العام أو رسائل الأعضاء لمجرد اختبار المعاينة؛ لم يحدث تحقق حي هنا.
8. **الغرف وLFG:** اختبر `/gameroom` على قناة/عضو تجريبيين. المسار المحروس يتطلب `GAME_ROOM_RESERVATIONS_ENABLED=1` ومخطط phase2 الموافق، وLFG يتطلب `LFG_NOTIFICATIONS_ENABLED=1` واشتراكًا صريحًا للمستخدم؛ لا ترفع هذه المفاتيح إلا في عملية اختبار Staging مستقلة بعد تطبيق proposal على نسخة Staging المعزولة ومراجعتها. ابدأ بـ`GAME_ROOM_CLEANUP_ENABLED=0` دائمًا؛ لا تختبر الحذف التلقائي إلا بخطة منفصلة على قناة مؤقتة وموافقة صريحة. تحقق من عدم وجود mentions جماعية ومن بقاء الحالات الملتبسة للمراجعة.
9. **المتجر:** اختبر لوحة المتجر والنماذج والتذكرة الخاصة باستخدام بائع/مشتري تجريبيين وخدمة وهمية. تأكد من حدود الوصول والخصوصية وسجل الصفقة. لا تستخدم دفعًا أو بيانات/خدمات/أعضاء حقيقيين، ولا تحذف سجلًا ملتبسًا لإعادة الاختبار.
10. **MVP:** نفّذ `/mvp` أولًا بمعاينة `publish=false` على XP تجريبي. النشر الفعلي يرسل بطاقة ويمنح مكافأة للفائز؛ لا تختبر `publish=true` إلا في قناة Staging وبفائز/قاعدة تجريبية وبعد backup وموافقة منفصلة. استخدم `/update preview_mvp` لمراجعة المحاولات المعلقة فقط؛ لا يعاين النشر ولا يحسم محاولة مجهولة. لا تسوِّ محاولة مجهولة آليًا.

## 5. إغلاق الجولة ومعايير التوقف

أوقف بوت Staging، أعد المفاتيح الاختيارية إلى `0`، واحفظ سجل الاختبار وسجل الأخطاء ونسخة Staging المشفرة ومفتاح استعادتها منفصلًا. افحص عدم وجود intents `reserved` أو `unknown` بلا مراجعة، وعدم وجود duplicate/مورد أو صلاحيات خرجت عن المتوقع. إذا حدث timeout بعد طلب Discord أو فشل حفظ SQLite، **لا تعاود الإجراء** قبل فحص Discord والنسخة المستعادة يدويًا.

لا تُوصَ بالإنتاج إلا بعد نجاح كامل للاختبارات المحددة، مراجعة بشرية مستقلة للنتائج/النسخة وخطة رجوع، ومعرفة نسخة Python الفعلية على المضيف. هذا الدليل لا يفعّل `AUTO_MIGRATIONS_ENABLED` ولا يطبق phase SQL على Staging/الإنتاج، ولا يفعّل ميزة معطلة أو يشكل موافقة نشر.
