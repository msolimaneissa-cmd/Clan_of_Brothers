<div align="center">

# Clan of Brothers

**بوت Discord لإدارة المجتمع، التفاعل، الغرف والفعاليات**

Python · discord.py · SQLite

[دليل الملفات](#دليل-الملفات) · [التشغيل](#التشغيل-والإعداد) · [الحالة والقيود](#الحالة-والقيود) · [التوثيق](#التوثيق) · [التغييرات](CHANGELOG.md)

</div>

> **حالة المشروع:** يحتوي المستودع على بوت قائم وميزات قيد الإعداد والمراجعة. وجود الأمر أو الزر في الكود لا يضمن عمله في سيرفرك، ولا يثبت دمج الكود نشره على الاستضافة. راجع [حالة التسليم](docs/DELIVERY_STATUS.md) قبل التشغيل أو التعديل.

## ماذا يحتوي البوت؟

- **المجتمع:** لوحات وتفعيل، ترحيب، رتب، دعوات، ملفات أعضاء ومستويات؛ `/about` يعرّف بالبوت و`/help` يعرض الأوامر المتاحة حسب الرتبة.
- **الغرف وصناع المحتوى:** غرف ألعاب وصوت، أدوات للستريمرز وإدارة قنواتهم.
- **الإدارة:** أوامر إشراف، إعداد هيكل السيرفر، مراجعة اللوحات، ومؤشرات صحة البوت.
- **الأنشطة:** XP، مهام، هدايا وفعاليات مجتمعية؛ `/receipts` يعرض لصاحب الطلب إيصالاته الخاصة فقط عند توفر الجداول.
- **ROB RUN:** `/rob collections` يتيح بحثًا خاصًا في لقطة 31/34 مجموعة، و`/rob api` يعرض JSON الخام من المسارات الموثّقة عند الطلب مع كاش وإسناد MetaForge. تفاصيل القيود والصور في [دليل ROB RUN](docs/ROB_RUN_DISCORD.md).
- **المحتوى والنسخ:** توجد معاينات وسجلات وأدوات تجريبية؛ هذا لا يعني أن نشر الأخبار والعروض أو النسخ المشفّر جاهز للإنتاج.
  `/news_preview` يدعم `cs2` و`pubg-battlegrounds` و`apex-legends` و`overwatch-2` من عناوين Steam محددة فقط. الألعاب غير CS2 تتطلب اختيارها مسبقًا بـ`/content_game`؛ المعاينة خاصة ولا تنشر. لا تزال الإتاحة والدقة وروابط الوجهة غير متحققة مستقلًا.

القائمة تعريف بالأنظمة الموجودة في الكود، وليست شهادة بأن كل مساراتها مكتملة أو مختبرة حيًا. لا تتضمن دفعًا إلكترونيًا.

### Bio جاهز للصق في ملف تعريف البوت

```text
🎮 Sam Official — بوت مجتمع Clan of Brothers للألعاب؛ غرف ذكية، فعاليات وأدوات تفاعل بالعربية والإنجليزية. جرّب /about أو /help.
```

`/about` يرسل بطاقة معلومات خاصة ومتاحة قبل التفعيل وفي الخاص. الحضور الديناميكي يتناوب في مهمة خلفية واحدة، ويستخدم أعدادًا من كاش Discord فقط ولا يقرأ قاعدة البيانات؛ تحديث الحالة نفسه يُرسل عبر Discord من دون انتظار داخل مستمع الحدث. اختبارات التنسيق والحضور صناعية، ولم يُختبر العرض على عميل Discord حي.

يعتمد تنسيق BiDi على سياق RTL قوي لأي سطر يحوي حروفًا عربية؛ تبقى الإنجليزية والأوامر والمعرّفات والأرقام معزولة بـ`LRI…PDI`، بينما تظهر العربية يمينًا والمقاطع اللاتينية يسارًا. تشمل الاختبارات الرسائل والإيمبدات والتذييلات وأسماء الغرف، مع محاكاة لترتيب UAX #9؛ لا تثبت ذلك بصريًا على تطبيق Discord أو كل الخطوط والأجهزة.

## دليل الملفات

**ابدأ هنا:**

| المسار | دوره |
| --- | --- |
| [`main.py`](main.py) | نقطة بدء التشغيل والمشرف واستعادة ملفات التحديث. |
| [`bot.py`](bot.py) | البوت الأساسي، أحداث Discord والأوامر واللوحات والمهام. |
| [`config.py`](config.py) | واجهة الإعدادات وأسماء الرتب والقنوات والنصوص. |
| [`settings.py`](settings.py), [`bidi_utils.py`](bidi_utils.py) | تحميل والتحقق من البيئة وتنسيق الاتجاه؛ يعيد `config.py` تصدير وظائف الاتجاه. |
| [`cogs/social.py`](cogs/social.py) | الميزات الاجتماعية والأوامر والواجهات والجدولة؛ خدماتها وحالتها مرتبطة بمثيل Cog. |
| [`cogs/admin.py`](cogs/admin.py) | `/wipe` و`/update` ومعاينات الإدارة؛ المسح والإصلاح غير الافتراضي عمليات مؤثرة. |
| [`cogs/welcome_preview.py`](cogs/welcome_preview.py) | أمر معاينة الترحيب؛ يستخدم مُنشئ البطاقة والواجهة الموجودين في البوت. |
| [`cogs/profile_leaderboard.py`](cogs/profile_leaderboard.py) | منطق البروفايل والترتيب الخاص؛ يعتمد على الخدمات المشتركة في البوت. |
| [`cogs/tickets.py`](cogs/tickets.py) | واجهات التذاكر ومراجعة طلبات صناع المحتوى؛ تعتمد على خدمات البوت المشتركة. |
| [`cogs/shop.py`](cogs/shop.py) | واجهات السوق والصفقات وتقييمات البائعين؛ تعتمد على خدمات البوت المشتركة. |
| [`cogs/verification.py`](cogs/verification.py) | بوابة التفعيل والكابتشا وحارس أوامر السلاش؛ حالة الكابتشا مؤقتة في الذاكرة. |
| [`cogs/rob_run.py`](cogs/rob_run.py) | أوامر ROB RUN وفهرس المجموعات ولوحات قنوات Run ومراجعة التحديثات المنفصلة. |
| [`rob_run_api.py`](rob_run_api.py) | عميل MetaForge API عند الطلب؛ مسارات ثابتة، كاش، إسناد، وحدود نقل/معدل. |
| [`rob_run_catalog.py`](rob_run_catalog.py) | لقطة المجموعات المحلية القابلة للبحث؛ متعمدة الجزئية لأن API لا يوثّق مجموعة collections. |
| [`requirements.txt`](requirements.txt) | مكتبات التشغيل الأساسية وإصداراتها. |
| [`assets/`](assets/) | الصور والخطوط والأصول؛ بعض صور `discord_portal/` مخصصة للهوية وليست كودًا. |

**ملفات مساندة — ليست ملفات اختبارات يمكن حذفها عشوائيًا:**

| المسار | دوره |
| --- | --- |
| [`db/schema.py`](db/schema.py) | تهيئة مخطط SQLite الأساسي على اتصال يمرره المستدعي؛ ما زال `bot.py` يفتح القاعدة عند الاستيراد. |
| [`db/migration_runner.py`](db/migration_runner.py) | مشغّل migrations اختياري عند الإقلاع، مع backup-first وسجل checksums ومعاملات لكل ملف؛ مغلق افتراضيًا. |
| [`db/config_store.py`](db/config_store.py), [`db/staff_roles.py`](db/staff_roles.py), [`db/update_store.py`](db/update_store.py) | خدمات قاعدة البيانات للإعدادات، رتب الإدارة الموثوقة وسجل التحديثات. |
| [`db/backup.py`](db/backup.py) | إنشاء نسخ SQLite محلية محدودة ومدارة مع تدوير وحصة؛ المهمة الدورية opt-in وليست اعتمادًا إنتاجيًا. |
| [`db/receipts.py`](db/receipts.py) | قراءة محدودة لإيصالات صاحب الطلب فقط؛ لا تُنشئ الجداول أو تطبق ترحيلات. |
| [`db/ticket_summary.py`](db/ticket_summary.py) | قراءة سياق صاحب التذكرة في لقطة محلية للعرض الخاص بالطاقم. |
| `db/gifts.py` | خدمة معاملات هدايا XP بإيصال لكل تفاعل؛ تتطلب المخطط المقترح. |
| `db/xp.py` | عمليات XP ذرية مشتركة مع الهدايا؛ المسارات القديمة لم تُنقل كلها بعد. |
| `runtime_health.py` | قراءة أفضل ما يتاح من حدود واستهلاك ذاكرة cgroup. |
| `runtime_cache.py`, `runtime_logging.py`, `image_resources.py` | حدود لحالة الكاشات المؤقتة، سجل دوّار محدود، وإدارة موارد/أحجام صور البطاقات. |
| `streamer_audit.py` | تدقيق محدود لسجلات صناع المحتوى. |
| `game_room_identity.py`, `game_room_reservations.py` | هوية الغرف وتقاريرها ومسار الحجز المقترح. |
| `panel_publish_store.py` | سجل محاولات نشر اللوحات. |
| `safe_source_fetch.py` | جلب محدود لمصادر المحتوى. |
| `content_validation.py`, `content_outbox.py`, `content_sync.py`, `content_publisher.py` | تحقق المحتوى وسجل النشر والمزامنة المحروسة. |
| `guild_content_settings.py`, `content_game_preferences.py` | إعدادات المحتوى وتفضيلات الألعاب. |
| `migration_readiness.py` | فحص جاهزية المخطط. |
| `migration_rehearsal.py` | تجربة ترحيل منفصلة على نسخة معزولة؛ ليست ترحيل إنتاج. |
| `backup_cli.py`, `encrypted_backup.py` | CLI محلي منفصل، ومكوّن تشفير للمسار الدوري/اليدوي عند تثبيت الاعتمادات الاختيارية؛ كلاهما غير معتمد للإنتاج. |
| `requirements-backup.txt` | اعتماد اختياري يضم `requirements.txt` و`cryptography`; لا يُثبّت مع متطلبات التشغيل الأساسية. |
| [`migrations/`](migrations/) | 17 ملف SQL للمراحل 1–9 و11–18؛ تُطبّق فقط عبر المشغّل الاختياري بعد تفعيله صراحةً، وليس عند الإعداد الافتراضي. |
| [`tests/`](tests/) | اختبارات ومحاكاة للتطوير، وليست نقطة تشغيل البوت. |
| [`docs/`](docs/) | الخطط والتقارير وأدلة التشغيل والقيود. |
| `.agents/skills/` | إرشادات مساعدة للتطوير؛ تحميلها تلقائيًا يعتمد على الأداة. |

ملفات Python المساندة في الجذر جزء من المشروع؛ بعضها يستورده البوت مباشرة حتى لو كانت الميزة التي تخدمها معطلة. **لا تحذفها ولا تنقلها منفردة من الاستضافة**؛ التحريك يتطلب تعديل الاستيراد ومسارات التشغيل والاختبارات وخطة نشر ورجوع. اختبارات `tests/` والتوثيق منفصلان عن نقطة التشغيل، لكن لا تعتمد على حذف أي مجلد لتقليل RAM: حجم الملفات على القرص ليس استهلاك الذاكرة.

## التشغيل والإعداد

### المتطلبات

- Python 3.12 هو خيار الاستضافة المقترح؛ التحقق المحلي الحالي على Python 3.11.2، وGitHub Actions يشغّل الاختبارات والـlint على Python 3.12. ملفات التثبيت محددة في `requirements.txt` (Pillow 13 يتطلب Python 3.11+، وdiscord.py 2.7.1 يجلب `audioop-lts` تلقائيًا على Python 3.13+). لا يتيح المستودع معرفة نسخة الاستضافة الفعلية؛ سجّل `python --version` من لوحة/سجل الاستضافة قبل Staging ولا تعتبر CI إثباتًا لبيئة المضيف.
- تطبيق Discord وتوكن بوت محفوظان بأمان. الكود يطلب privileged intents للأعضاء والحضور ومحتوى الرسائل؛ يلزم تفعيلها في Discord Developer Portal إن كانت متاحة للتطبيق، ومنح الصلاحيات المناسبة حسب الأنظمة المستخدمة.
- مساحة دائمة قابلة للكتابة لـ SQLite وملفاتها المرافقة، إذا كانت الاستضافة توفرها. لا نفترض أن ملفات الاستضافة دائمة أو أن النسخ الاحتياطي مفعل.

### المتغيرات الأساسية

| الاسم | الغرض |
| --- | --- |
| `BOT_TOKEN` أو `DISCORD_TOKEN` | توكن Discord السري. لا تضعه في GitHub أو README أو صورة. |
| `OWNER_IDS` | مطلوب قبل اتصال البوت: معرّفات المالكين كأعداد موجبة مفصولة بفواصل، من إعدادات بيئتك الخاصة. |
| `PRIMARY_GUILD_ID` | مطلوب عند تفعيل قفل السيرفرات الافتراضي؛ معرّف السيرفر الأساسي من بيئتك الخاصة. |
| `GUILD_ID` | اختياري: معرّف السيرفر لمزامنة أوامر السيرفر وإضافته للسيرفرات المسموح بها. |
| `DB_FILE` | مسار قاعدة البيانات؛ الافتراضي `clan_brothers.db` داخل المشروع. المسار النسبي يُحل بالنسبة للمشروع. |
| `BOT_TIMEZONE` | المنطقة الزمنية؛ الافتراضي `Africa/Cairo`. |
| `CB_SINGLE_PROCESS` | اختياري: `1` يشغّل البوت في العملية الأمامية دون مشرف فرعي؛ استخدمه فقط مع إيقاف auto-updater واعتماد الاستضافة لإعادة التشغيل بعد الخروج. الافتراضي `0`. |
| `BACKUP_ENABLED` | النسخ المحلي اليومي opt-in؛ الافتراضي متوقف. لا يغيّر سجلات قاعدة المصدر ولا يشغّل الصيانة. لا يرفع النسخ إلى Discord أو تخزين خارجي. |
| `PURGE_EXPIRED_ENABLED` | صيانة يومية منفصلة لحذف بعض السجلات المنتهية؛ الافتراضي متوقف. لا تُفعّلها بمجرد الرغبة في النسخ الاحتياطي. |
| `AUTO_MIGRATIONS_ENABLED` | تطبيق ملفات `migrations/phase*.sql` عند بدء التشغيل؛ الافتراضي `0`. هذا المفتاح لا يعطل تهيئة المخطط الأساسي عبر `db/schema.py`. إذا فُعّل على قاعدة موجودة، تُنشأ نسخة موثقة قبل bootstrap وتطبيق SQL، ويتوقف الإقلاع عند فشل النسخ أو اختلاف المخطط/الـchecksum. لا تفعّله على قاعدة فعلية دون مراجعة وموافقة وخطة استعادة مستقلة. |
| `BACKUP_DIR`, `BACKUP_KEEP`, `BACKUP_MAX_BYTES`, `BACKUP_TOTAL_MAX_BYTES` | مسار النسخ، عدد النسخ المدارة (1–2، الافتراضي 2)، حد لكل قاعدة (الافتراضي 8 MiB، والحد الأعلى 16 MiB)، وحصة المجلد (الافتراضي والحد الأعلى 20 MiB). الملفات غير المُدارة لا تُحذف وتدخل في الحصة. |
| `BACKUP_ENCRYPTION_KEY` | اختياري: مفتاح AES-GCM بطول 32 بايت ممثل بـ64 خانة hex. دون مفتاح تكون النسخة محلية plaintext؛ عند ضبطه يحتاج المسار المشفّر تثبيت `requirements-backup.txt`، ويفشل بأمان إذا غابت الاعتمادات ولا يخفض التشفير تلقائيًا. راجع التخزين وخطة الاستعادة قبل التفعيل. |
| `LOG_FILE`, `LOG_MAX_BYTES` | سجل دوّار افتراضيًا في `.runtime/bot.log`؛ 2–5 MiB ونسختان محفوظتان، مع متابعة التسجيل على console إذا تعذر الملف. |
| `STREAMER_AUTO_ARCHIVE_ENABLED`, `LEGACY_CHANNEL_CLEANUP_ENABLED` | عمليتان قد تنقلان/تحذفان قنوات؛ الافتراضي متوقف. لا تضبطهما إلا في Staging منفصل بعد مراجعة أثر Discord. |
| `STRICT_GUILD_LOCK`, `ALLOWED_GUILD_IDS` | قفل السيرفرات مفعّل افتراضيًا؛ قائمة المسموح بها تشمل `PRIMARY_GUILD_ID` و`GUILD_ID` و`ALLOWED_GUILD_IDS` المفصولة بفواصل. راجعها قبل التشغيل: البوت قد يغادر سيرفرًا غير مسموح. |

استخدم `.env.example` كقائمة كاملة لإعدادات التشغيل؛ انسخه محليًا إلى `.env`، ثم أدخل التوكن والمعرّفات الخاصة في لوحة الاستضافة أو ملف محمي. يحمّل `main.py` الملف قبل اختيار وضع الإقلاع، ومتغيرات بيئة المضيف الموجودة لها الأولوية. أي رقم غير صالح يوقف التحميل برسالة باسم المتغير؛ غياب المالك أو السيرفر الأساسي مع القفل يمنع الاتصال. لا ترفع ملف `.env` أو تضع أسرارًا حقيقية في المستودع.

التثبيت المعتاد `requirements.txt` لا يثبت `cryptography`. عند اختيار النسخ المشفّر ثبّت `requirements-backup.txt` أيضًا؛ أما النسخ plaintext المحلي فلا يحتاج هذا الاعتماد. `CB_SINGLE_PROCESS=1` مناسب لمضيف محدود الذاكرة فقط مع auto-updater معطّل وإعادة تشغيل خارجية موثوقة.

متغيرات `AUTO_UPDATE_REPO` و`AUTO_UPDATE_BRANCH` و`AUTO_UPDATE_TOKEN` تخص **محدّث البوت الداخلي المعطّل**، ولا يشغّل وجود التوكن التحديث. إعدادات الاستضافة مثل `GIT_REPO` و`GIT_BRANCH` تخص الاستضافة، لا يقرأها الكود هنا؛ صيغة حقول Bothosting وسلوك النشر غير مؤكدين من هذا المستودع. لا تشارك أي توكن أو قيم حساسة.

### تثبيت وتشغيل

للتثبيت اليدوي في بيئة تملكها، وبعد مراجعة البيانات والآثار:

```bash
python -m pip install -r requirements.txt
python main.py
```

عيّن المتغيرات السرية عبر بيئة الاستضافة قبل التشغيل. في Bothosting اختر Python 3.12 وملف البدء `main.py`، واجعل مجلد التطبيق والتثبيت يشيران للمجلد الذي يحتوي `main.py` و`requirements.txt` **بعد التأكد من موقع الملفات الفعلي**. المستودع العام: `https://github.com/msolimaneissa-cmd/Clan_of_Brothers` وفرع المصدر `main`؛ نجاح الربط والتنزيل أو صيغة خانات اللوحة لم يُتحقق منها. إذا كانت الملفات فارغة، إعداد المتغيرات وحده لا يثبت تنزيل المشروع.

**قبل تشغيل حي:** راجع الأذونات وآثار البدء: الكود يزامن أوامر Discord، وقد يحدّث لوحات مسجلة وصلاحيات أو موارد أخرى عند البدء وفي المهام. لا تستخدم `/setup` أو `/wipe` أو أوامر الإصلاح على أساس أنها معاينة؛ يمكن أن تغير السيرفر، و`/wipe` خطير جدًا. قبل استبدال مشروع أو ترحيل بيانات موجودة احتفظ بنسخة قابلة للاستعادة واختبر الاستعادة مستقلًا؛ لا تحذف الأصل أو النسخ. لا تنقل أو تفحص أدلة الحادث المجمدة بأدوات SQLite.

### الترحيلات والاختبارات

ملفات `migrations/*.sql` تغييرات SQL مقترحة لمخطط قاعدة البيانات. يوجد حاليًا **17 ملفًا**: المراحل 1–9 و11–18؛ لا يوجد ملف phase10. يتحقق `migration_readiness.py` و`migration_rehearsal.py` و`db/migration_runner.py` من الفهرس والكائنات المقترحة وعددها **52**. يطبق مشغّل بدء التشغيل الملفات بالترتيب الرقمي، بمعاملة مستقلة وسجل اسم/مرحلة/checksum لكل ملف؛ لكنه **اختياري ومغلق افتراضيًا** عبر `AUTO_MIGRATIONS_ENABLED=0`. إيقاف هذا المفتاح يعطل ملفات phase فقط، ولا يعطل تهيئة المخطط الأساسي عبر `db/schema.py`. عند تفعيله على قاعدة موجودة، يُنشئ backup متحققًا منه قبل bootstrap ومقترحات SQL، ويتوقف عند فشل النسخ أو وجود كائنات migration غير مسجلة أو اختلاف checksum/المخطط. لا يشخّص تلقائيًا قاعدة قديمة ولا يوافق على تشغيل فعلي.

`migration_rehearsal.rehearse(path)` ينسخ قاعدة موجودة إلى الذاكرة، ويرفض غياب جداول الستريمر الأساسية أو اختلاف الكائنات المقترحة، ثم يفحص `PRAGMA integrity_check`؛ لا يكتب مخططًا مرحليًا إلى المصدر، ولا يثبت توافق بيانات الإنتاج أو يوافق على migration. اختبر الترقية المتدرجة عبر المراحل الموجودة حتى phase18 على **نسخة مستعادة منفصلة فقط**؛ راجع [دليل Staging](docs/STAGING_RUNBOOK.md) للأوامر وتسلسل الاستعادة. لا تفعّل المشغّل أو تطبق migration على قاعدة فعلية دون مراجعة البيانات والنسخة القابلة للاستعادة وموافقة مستقلة. `phase6` مطلوب لإيصالات `/gift`، لكنه لا يهاجر البيانات القديمة ولا يجعل Discord وSQLite معاملة واحدة.

للاختبارات استخدم نسخة مشروع مؤقتة داخل حاوية أو chroot بلا شبكة ولا ملفات إنتاج؛ **استيراد `bot.py` يهيئ قاعدة البيانات** وبعض الاختبارات تستعمل عمليات مستقلة. بيئة التطوير المنفصلة موصوفة في `requirements-dev.txt`؛ لا تثبّت أدوات الاختبار في بيئة الإنتاج. شغّل:

```bash
python -m pytest -q
ruff check .
```

يُشغّل GitHub Actions في `.github/workflows/ci.yml` الاختبارات وRuff على Python 3.12 عند الدفع أو فتح/تحديث PR. تحذير `audioop` على Python 3.11 تحذير إهمال من discord.py وليس خطأ بدء تشغيل. `pytest.ini` يحدد نطاق event loop لتجنب تحذير إعداد pytest-asyncio. لا تستخدم الأدلة المجمدة أو قاعدة فعلية كاختبار، ولا تعتبر نجاح الاختبارات محاكاةً للنشر الحي.

### أوامر للمراجعة

- `/help`: دليل الأوامر حسب الصلاحيات.
- `/health`: مؤشرات المهام والذاكرة التقريبية عندما تكون متاحة؛ ليست قياسًا شاملًا لحساب الاستضافة.
- `/update` مع `review_all`: ملخص محدود للقراءة فقط؛ و`updater_status` يعرض حالة المحدّث دون إثبات النسخة المنشورة.
- `/panel_audit` لمراجعة مرشحات اللوحات؛ `/panel_recover` يتضمن مسار اعتماد يدوي وليس عملية قراءة فقط في كل استخداماته.
- `/streamer_audit` و`/game_room_audit` للمراجعة المحدودة. التفاصيل والحدود في [حالة التسليم](docs/DELIVERY_STATUS.md).

توفر الأوامر وصلاحياتها يعتمد على النسخة المنشورة والمزامنة وإعدادات Discord. لا تستخدم خيارًا إداريًا لتغيير الموارد قبل فهم أثره.

## الحالة والقيود

| النظام | الحالة في الكود الحالي |
| --- | --- |
| محدّث البوت الداخلي | **معطّل**؛ لا يكفي ضبط متغير أو توكن لتشغيله. نشر GitHub بواسطة الاستضافة نظام منفصل وغير متحقق منه. |
| مشرف التشغيل | `CB_SINGLE_PROCESS=1` اختياري لتشغيل عملية واحدة مع تعطيل auto-updater؛ يعتمد الاسترجاع بعد الخروج على إعادة تشغيل المضيف. لم يُختبر على Bothosting حيًا. |
| حذف الغرف تلقائيًا | **معطّل**؛ تنظيف الصوت المؤقت يترك intent دائمًا يمنع إعادة المحاولة العمياء عند الغموض، لكن التشغيل الحي والتسوية اليدوية لم يُختبرا. الحذف اليدوي وبعض العمليات الأخرى قد تغيّر Discord. |
| النسخ اليومي المحدود | **متوقف افتراضيًا** عبر `BACKUP_ENABLED`; عند التفعيل يحفظ محليًا مع تدوير حتى نسختين وحصة قصوى 20 MiB، ولا يشغّل `purge_expired`. التشفير يتطلب `requirements-backup.txt` ومفتاحًا صالحًا؛ دونه plaintext محلي. لا يوجد رفع خارجي أو اعتماد إنتاجي. |
| صيانة `purge_expired` | **متوقفة افتراضيًا** خلف `PURGE_EXPIRED_ENABLED=1` المستقل؛ قد تحذف سجلات منتهية ولا ترتبط بالنسخ. |
| نشر لوحات جديدة / نشر العروض القديم | **معطّل افتراضيًا**؛ مراجعة اللوحات المسجلة قد تعدّلها عند الطلب أو بدء التشغيل. |
| حجز الغرف المحمي | غير مفعّل افتراضيًا؛ يتطلب `GAME_ROOM_RESERVATIONS_ENABLED=1` ووجود مخطط phase2/8/9 حسب المسار. مشغّل migrations الاختياري مغلق افتراضيًا، وأي تفعيل يحتاج مراجعة backup والمخطط ونسخ البوت القديمة. عند وجود مخطط الحجز يرفض الوضع القديم إنشاء الروم بدل تجاوز السجل. |
| نشر المحتوى المحروس | **متوقف افتراضيًا** ويتطلب تفعيلًا عامًا ولكل مصدر، ومخططات SQLite مقترحة؛ اختبار محلي فقط. |

آخر تحقق لهذا التغيير محليًا على Python 3.11.2، مع قاعدة مؤقتة وهويات Discord فارغة: pytest **1091 passed** و**129 subtests**، مع تحذير `audioop` deprecation واحد معروف؛ نجح `ruff check .` و`compileall` و`pip check` و`git diff --check`. كما نجحت CI على Python 3.12 في PR #100. لم يحدث اختبار مباشر لـDiscord أو Bothosting أو تحقق من نشر النسخة أو استهلاكها تحت ضغط. لا ضمان لانعدام الأعطال أو اكتمال الأزرار. حالة التفاصيل قابلة للتغير؛ راجع [حالة التسليم](docs/DELIVERY_STATUS.md).

### نشر المحتوى المحروس | Guarded content

`CONTENT_AUTOPUBLISH_ENABLED=1` في `.env` أو بيئة التشغيل يفعّل مهمة المحتوى عند بدء البوت؛ الافتراضي وأي قيمة أخرى يبقيانها متوقفة. ضبط المفتاح وحده لا يكفي: يلزم إعداد قناة لكل مصدر عبر `/content_settings` ثم تفعيل المصدر صراحةً من نفس الأمر بواسطة الإدارة. لتوقيف مصدر استخدم `disable`؛ إعادة تعيين القناة توقفه أيضًا. لأخبار Steam اختر اللعبة بـ`/content_game`، واضبط وفعّل مصدرها المطابق. الألعاب المدعومة هي `cs2` و`pubg-battlegrounds` و`apex-legends` و`overwatch-2`. الخيارات الأخرى لا تُجلب تلقائيًا. لا تغيّر `.env` أو تفعّل النشر على الإنتاج قبل مراجعة الخطة.

المهمة كل 30 دقيقة وتنشر بحد أقصى 3 رسائل جديدة لكل سيرفر في الدورة، وتراجع الرسائل المسجّلة وتعدّلها في مكانها فقط إذا تطابق المعرّف والقناة والمؤلف والعلامة. الحجوزات قبل الإرسال؛ نتيجة الإرسال المجهولة أو فشل تسجيلها تبقى معلّقة للمراجعة، بلا إعادة إرسال أو حذف تلقائي. لا توجد أداة تلقائية لتسوية الحالات المجهولة؛ مراجعة Discord والسجل يدويًا لازمة. فحص القناة والصلاحيات يعتمد على cache، وSQLite وDiscord ليسا معاملة واحدة. السجلات والرسائل القديمة غير المسجلة في outbox لا تُكتشف تلقائيًا وقد تتكرر؛ راجعها قبل التفعيل. محتوى المصادر والروابط وأسعار العروض غير متحقق منها مستقلاً، ولا ضمان لصلاحية العرض أو خلوه من رسوم. الإشارات معطّلة. هذا المسار اختُبر بمحاكاة فقط ولم يُتحقق منه على Discord حيًا.

يعتمد المسار على مخططات phase 3 و4 و5 من `migrations/`. يمكن لمشغّل بدء التشغيل الاختياري تثبيتها فقط عند ضبط `AUTO_MIGRATIONS_ENABLED=1`؛ الافتراضي `0`، والنشر نفسه لا يثبت أي مخطط. راجع توافق المخطط وخذ نسخة قابلة للاستعادة وجرّب خطة الترحيل قبل الإنتاج. راجع قسم غرف الألعاب أدناه للتغييرات اللاحقة.

### حجز غرف الألعاب

`GAME_ROOM_RESERVATIONS_ENABLED=1` يختار مسار الحجز المحروس، والافتراضي متوقف. إذا وُجدت جداول الحجز، يرفض المسار القديم الإنشاء حتى لو السجل فارغ؛ هذا يمنع تجاوز الحجوزات عند إيقاف المفتاح. لا يوقف الكود نسخ البوت القديمة ولا يحمي من ترحيل متزامن معها: أوقف كل النسخ القديمة قبل أي ترحيل أو تغيير وضع، وراجع البيانات وخذ نسخة قابلة للاستعادة وجرّب الخطة. المسار مختبر محليًا فقط، ولم يُتحقق منه على Discord حيًا. بعد حذف قناة مؤكد، تُحذف سجلات الغرفة والحجز في معاملة SQLite؛ فشل التسجيل بعد حذف Discord يحتاج مراجعة يدوية، لأنهما ليسا معاملة واحدة.

التنظيف التلقائي معطّل افتراضيًا؛ لا تفعّله للإنتاج قبل اختبار تكامل وموافقة صريحة.

## التوثيق

- [حالة التسليم والميزات الناقصة](docs/DELIVERY_STATUS.md)
- [خطة ترقية السيرفر](docs/SERVER_UPGRADE_PLAN.md)
- [الجرد المتوقع من الكود](docs/SERVER_EXPECTED_INVENTORY.md)
- [سجل العمل والقرارات](docs/AGENT_WORKBOARD.md)
- [دليل نموذج النسخ المشفر وحدوده](docs/OFFLINE_BACKUP_GUIDE.md)
- [سجل التغييرات](CHANGELOG.md)

زر **ملخص العضو / Staff Summary** في تذكرة الدعم يعيد فحص صلاحية الطاقم عند الضغط، ويعرض المستوى والتفعيل وعدد التحذيرات وتسجيل الستريمر في رد خاص مؤقت فقط. حالة التفعيل قد تكون غير معروفة إذا لم تتوفر بيانات العضو أو الرتبة في ذاكرة البوت؛ تعذّر قراءة البيانات لا ينشر الملخص. الزر يظهر على التذاكر الجديدة؛ تسجيل العرض بعد إعادة التشغيل لا يضيفه تلقائيًا للرسائل القديمة؛ التحقق محلي بمحاكاة Discord فقط، ولم يُختبر على سيرفر حي.

`/receipts` خاص بصاحب الطلب وفي السيرفر فقط، ويعرض آخر 10 إيصالات هدايا وزينة مرتبة بمعرّف التفاعل. سعر الزينة المعروض هو المسجّل وليس بالضرورة المبلغ المخصوم؛ السجل ليس كشف حساب كاملًا، وقد يُمسح مع `/wipe`. يعتمد على `phase6` و`phase7` ويفشل بأمان عند غيابهما؛ لا يطبّق أي ترحيل. اختبار محلي فقط.

**تنبيه:** مسار `/gift` الجديد يتطلب جدول `gift_transfers` من `phase6_gift_transfers.sql`؛ بدونه يفشل مغلقًا ولا يُنقل XP. الملف لا يطبقه الأمر نفسه؛ في هذا الفرع يستطيع مشغّل بدء التشغيل تطبيقه فقط عند تفعيل `AUTO_MIGRATIONS_ENABLED=1`، وبعد backup عند وجود قاعدة. الإيصال يمنع تكرار نفس معرف التفاعل فقط، لا طلبًا جديدًا بعد رد مفقود. تحديث رتب Discord بعد تثبيت المعاملة منفصل وقد يفشل. لم يختبر المسار حيًا؛ راجع [سجل العمل](docs/AGENT_WORKBOARD.md) قبل أي نشر أو ترحيل.

## للمساهمين

حافظ على أسماء الرتب والقنوات وواجهات الأزرار القائمة دون تغيير غير مدروس. لا تستخدم بيانات فعلية أو أدلة مجمدة للاختبارات؛ `bot.py` يفتح قاعدة SQLite عند الاستيراد، لذلك يلزم عزل العملية وتعيين `DB_FILE` لمسار صناعي آمن قبل الاستيراد، وليس تشغيل الاختبارات عشوائيًا على الاستضافة. لا تضع أسرارًا أو قواعد حقيقية في Git. عند أي تغيير حدّث `CHANGELOG.md` وراجع هذا الدليل وحالة التسليم إن تغيّر السلوك أو الإعداد أو الحدود، وميّز الاختبار المحلي عن التحقق الحي. قالب طلب التغيير يذكّر بذلك، لكنه لا يضمن تحديث التوثيق تلقائيًا.

تستخدم مسارات XP المشمولة معاملات SQLite متسلسلة، وتربط مشتريات الزينة إيصالاتها بمعرف التفاعل. `/salute` لا يمنح XP مباشرة، ومكافأة MVP الحالية ليست XP. تحديد الدعوة من Discord قد يظل غير مؤكد؛ استعادة حجز الرومات الآمنة مؤجلة.

### متطلبات مخطط إيصالات XP
`migrations/phase7_xp_receipts_and_epoch.sql` ضروري لإيصالات الزينة وعلامة المسح، بالإضافة إلى phase6 للهدية. بدونه تتوقف معاملات الهدية والزينة و`/daily` والمهام والترحيب والتعريف ومكافأة wildcard عن العمل بأمان. لا يُطبّق تلقائيًا افتراضيًا؛ مشغّل migrations الاختياري مغلق ما لم يُضبط `AUTO_MIGRATIONS_ENABLED=1`. أوقف النسخ القديمة، وراجع خطة الترحيل وخذ نسخة قابلة للاستعادة وجرّبها قبل أي موافقة على الإنتاج. علامة المسح تعتمد على دقة ساعة المضيف مقارنةً بـDiscord ولا تمنع كل أحداث الخبرة الخلفية؛ حذف Discord وقاعدة البيانات ليس معاملة واحدة. التفاصيل والاختبارات في `docs/AGENT_WORKBOARD.md`.

تحديث علامة المسح: تُستخدم القيمة الأكبر من ساعة المضيف وتوقيتَي أمر `/wipe` وتأكيده من Discord. هذا يحمي حتى توقيت التأكيد، لكنه لا يثبت منع التفاعلات التي تبدأ بعد التأكيد وقبل إتمام المسح إذا كانت ساعة المضيف متأخرة.

> **استعادة حجز الغرف:** `/game_room_recover` أداة طوارئ للمالك أو الأدمن المعتمد، مع فحص Discord حي وتأكيد وتدقيق داخل SQLite. لا تعمل إلا في وضع الحجز المحمي (المعطّل افتراضيًا) وبعد وجود مخطط phase8؛ يمكن للمشغّل تطبيقه فقط إذا فُعّل `AUTO_MIGRATIONS_ENABLED=1` صراحةً، وليس افتراضيًا. ترفض الحجز الحديث أو غير المحمي، وأي إنشاء بدأ إرساله أو نتيجته مجهولة؛ لا يكفي مرور الوقت أو غياب الروم من الكاش. فحص الأسماء لا يثبت غياب غرفة أُعيدت تسميتها، وDiscord وSQLite ليسا معاملة واحدة.

### Panels implementation

Panel role-selection views, synchronization, bounded audit/recovery and gated publication live in [`cogs/panels.py`](cogs/panels.py); transactional publication reservations are in [`panel_publish_store.py`](panel_publish_store.py). New panel publication remains disabled by default. An uncertain send remains pending for manual review, and audit results cover only bounded, visible history; they do not prove a panel is absent throughout Discord. See [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) for current verification and limitations.

### Rooms implementation

Smart rooms, temporary voices, game rooms and admin room controls are implemented in [`cogs/rooms.py`](cogs/rooms.py), with the optional transactional game-room reservation primitives in [`game_room_reservations.py`](game_room_reservations.py). Automatic cleanup, opt-in LFG notifications, reservation-backed creation and backfill remain disabled by default. Temporary-voice cleanup keeps its ledger on cache misses and mismatched channels; phase18 adds a durable delete-intent fence so uncertain Discord outcomes and post-delete SQLite failures do not trigger blind retries. Only a provably unsent `prepared` intent is automatically recoverable. Smart-room reconciliation leaves unavailable, foreign, extra or mismatched resources for review and preserves valid occupied rooms while refreshing their cards. The deletion-intent table is installed only by the opt-in migration runner; cleanup itself remains hard-disabled, and live Discord behavior has not been tested. See [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) before considering rollout.

### Streamers and content

Streamer live selection, polling and notifications are in [`cogs/streamers.py`](cogs/streamers.py); content previews, settings, outbox audit and legacy free-game helpers are in [`cogs/content.py`](cogs/content.py). Content previews use [`safe_source_fetch.py`](safe_source_fetch.py), [`epic_offers.py`](epic_offers.py) and [`content_validation.py`](content_validation.py); [`content_sync.py`](content_sync.py) supplies tracked-only edits for the guarded publisher. Legacy free-game publishing stays disabled; streamer polling retains its existing behavior. See [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) for safety limitations and offline verification.

### Moderation and security

Moderation commands, profanity strikes, trap alerts, Anti-Nuke, raid/spam detection and lockdown are implemented in [`cogs/moderation.py`](cogs/moderation.py); event dispatch and trusted-role services remain in `bot.py`. These protections can change Discord permissions and punish members, and their behavior has not been verified on a live server. See [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) for the existing partial-failure and automatic-release limitations.

### Community, invites and welcome

Welcome and invite cards/tracking, greeting rewards, suggestion views and quick guides are implemented in [`cogs/community.py`](cogs/community.py); XP awards use [`db/xp_actions.py`](db/xp_actions.py). Invite attribution relies on visible Discord data and cached snapshots, not guaranteed identification. Media-host checks apply to configured media-only channels, not universally to suggestions; see [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) for limitations and offline verification.

### تنظيف غرف اللعب وLFG

إعداد `GAME_ROOM_CLEANUP_ENABLED=1` موجود لكنه **معطّل افتراضيًا**؛ فترة السماح `GAME_ROOM_CLEANUP_GRACE_SECONDS` افتراضيًا 300 ثانية (60–86400)، ويتطلب وضع حجز الغرف. اختُبر محليًا فقط؛ لا تفعّله في الإنتاج قبل اختبار تكامل وموافقة صريحة. الـmigration `migrations/phase9_room_cleanup_lfg.sql` ضمن inventory المشغّل الاختياري، لكنه لا يُطبّق عند الإعداد الافتراضي ولم يُطبّق على الإنتاج.

الإشعارات معطلة افتراضيًا، وتُتاح بـ `LFG_NOTIFICATIONS_ENABLED=1`؛ الأمر `/lfg_interest` يضبط اشتراك المستخدم لكل لعبة، وزر اللوحة يرسل رسائل خاصة للمشتركين المؤهلين بدون mass-ping وبحد أقصى 20 مرشحًا لكل طلب وحد ساعة بين المطالبات. الرسائل غير مؤكدة التسليم ولا يعاد إرسال المطالبة تلقائيًا؛ تغيّر حالة Discord وSQLite ليس ذريًا. فشل الإرسال أو انقطاع الاتصال يبقي المطالبة، وقد تحتاج مراجعة يدوية؛ الاختبارات محلية فقط ولم يُتحقق منها على Discord حيًا.

**حدود مهمة:** الحذف يفحص الاتصال والإشغال بعد فترة السماح وقبيل طلب Discord، ويتوقف إذا عاد مستخدم قبل الطلب. لكن Discord وSQLite ليسا معاملة واحدة: قد يدخل مستخدم بعد الفحص أو يتأخر حدث Discord أثناء وصول طلب الحذف، ولا يمكن إلغاء حذف وصل للخادم أو ضمان وصول الإشعار بعد تغيير الاشتراك أو الصلاحيات. حالات `prepared` و`dispatching` المتبقية تحتاج مراجعة بشرية؛ لا تُحذف أو يُعاد إرسالها تلقائيًا. أوقف كل نسخ البوت القديمة والمختلطة الإعدادات قبل أي ترحيل أو تبديل وضع، وراجع النسخة والاستعادة وخطة التراجع أولًا. لا يُثبت cache غياب الأعضاء عند عدم اكتمال الأحداث.

### سجل العضوية والدعوات

تسجيل دخول العضو وخروجه وعدّادات مغادرة المدعو منفصلة في [`db/member_history.py`](db/member_history.py) وتُنفّذ بمعاملات SQLite على اتصال مستقل؛ لا يوجد اتصال Discord أثناء المعاملة. تكرار المغادرة لا يكرر تعديل عدّاد الدعوة طالما حالة المغادرة محفوظة. حدث الدخول لا يحمل معرّفًا دائمًا في المخطط الحالي، لذلك تكرار تسليمه قد يزيد عداد الدخول؛ ترتيب أحداث Discord ونتائج الشبكة ليس مضمونًا. الاختبار محلي على قواعد مؤقتة فقط.

### حسابات منصات الستريمر

حفظ وفصل منصات الستريمر وتحديث حالة البث المجمّعة يستعملان [`db/streamer_accounts.py`](db/streamer_accounts.py) ومعاملات SQLite مستقلة؛ مزامنة قنوات Discord تتم خارج المعاملة. الطلب المكرر لنفس الحالة لا يكرر التعديل، لكن لا يوجد إيصال دائم للعملية، ولا ضمان لترتيب طلب قديم بعد تعديل أحدث. مسارات مراجعة الطلبات وكشف البث القديمة قد تتزامن معها، ونتائج Discord وSQLite ليست ذرية؛ الاختبارات محلية بمحاكاة فقط.

تسجيل حالة بث الستريمر الناتج عن Discord presence يستخدم [`db/streamer_presence.py`](db/streamer_presence.py) للتحقق من الحساب والقناة ثم تحديث الحالة والملخص ذريًا داخل SQLite. إعلان Discord خارج المعاملة: نتيجة إرسال أو تسجيل غير مؤكدة لا تثبت عدم النشر، والمسار القديم لا يملك حجزًا دائمًا يمنع إعادة إعلان لاحقة؛ يلزم مسار مراجعة وتسوية مستقل. الاختبارات محلية فقط.

لوحة حسابات الستريمر واعتماد رتبة المتابعين تستخدم [`db/streamer_registry.py`](db/streamer_registry.py)، وقراءة القنوات النشطة في [`db/streamer_accounts.py`](db/streamer_accounts.py). تغيّر الحساب أثناء اعتماد الرتبة يوقف المزامنة للمراجعة؛ قد تكون رتبة Discord قد أُنشئت بالفعل، لأن Discord وSQLite ليسا معاملة واحدة. الاختبارات صناعية فقط؛ راجع حدود السباقات في [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md).

بعض انتقالات حالة إعلان MVP تستخدم [`db/mvp_transitions.py`](db/mvp_transitions.py) باتصال SQLite مستقل؛ باقي المسار لم يُعزل بعد. انتهاء مهلة الإرسال وغياب الرسالة من فحص سجل محدود لا يسمحان بإعادة الإرسال تلقائيًا؛ تبقى الحالة للمراجعة اليدوية، وقد يتوقف إعلان لم يُرسل أصلًا. يلزم إيقاف النسخ القديمة التي لا تحترم هذا الحاجز. Discord وSQLite ليسا معاملة واحدة؛ الاختبارات محلية فقط، والتفاصيل في [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md).

**مراجعة حالات MVP المعلّقة:** للمشغّل المصرّح له، خطوات مراجعة سجلات البوت وقناة الإعلان الأصلية موجودة في [دليل العمل](docs/AGENT_WORKBOARD.md#mvp-ambiguous-case-review-for-an-authorized-operator). تتطلب صلاحية لسجلات الاستضافة ولقناة Discord؛ لا يوجد أمر أدمن يعرض قائمة شاملة أو يعالج الحالات، ولا تعيد الإرسال أو تعدّل القاعدة بناءً على بحث غير مكتمل.

بطاقة المستوى السريعة تقرأ الخبرة والترتيب والستريك من لقطة SQLite متسقة عبر [`db/profile_summary.py`](db/profile_summary.py)، بينما يوضح `/help` للعضو غير الموثّق خطوات البداية. الدليل إرشادي ولا يمنح صلاحيات؛ بعض الأوامر لها شروط إضافية. تفاصيل العمل غير المكتمل وحدود الاختبار في [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md).

لإدارة حالات MVP يمكن للمصرّح له بمستوى 4 اختيار `/update preview_mvp` لمعاينة خاصة محدودة للعمليات المعلّقة؛ قد تكون عملية الإرسال ما زالت جارية، ولا تفحص المعاينة Discord ولا تحسم النتيجة. لا توجد بعد أداة تسوية آمنة للحالات الغامضة في MVP أو outbox؛ لا تعِد الإرسال ولا تعدّل السجل بناءً على المعاينة وحدها.

معاينة `/update preview_structure` تشمل قناة الألعاب المجانية في تخطيط الألعاب الموحّد والمنفصل. هي مقارنة جزئية من الكاش فقط، وليست إثباتًا لترتيب السيرفر أو صلاحياته الفعلية.

تسوية حالات MVP وoutbox الغامضة مؤجلة إلى PR #83 لتصميم سجل تدقيق ومعاملة آمنة؛ معاينات PR #82 للقراءة فقط ولا تثبت نجاح أو فشل الإرسال.

`/control` لوحة خاصة ومؤقتة للمالك أو صاحب رتبة المؤسس الموثوقة؛ تتيح معاينات وتغيير تفضيل الألعاب وحالة مصادر أخبار Steam المُهيّأة عبر إجراء صريح، ولا تشغّل النشر تلقائيًا. لا تتضمن باقي وظائف لوحة التحكم الشاملة بعد. بطاقات Steam News تذكر تاريخ الخبر وتنبه أن المصدر غير متحقق منه. المصدر الجديد `epic-free` مستقل عن إعداد GamerPower القديم؛ يلزم تعيين قناة وتفعيله صراحةً بالإضافة إلى المفتاح العام المعطّل افتراضيًا. ترشح عروض Epic حسب السعر والمدة والنوع، دون ضمان صلاحية دائمة أو إتاحة في كل منطقة. رابط العميل معروض للنسخ وليس رابط Discord قابلًا للنقر. التفاصيل والقيود في [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md).

### Dynamic Steam news (PR #84)

Owners or the trusted founder can use `/control` to add up to 25 Steam App IDs per guild, with a name and a uniquely identified `GAM_NEWS` destination. New entries are disabled until explicitly enabled. This requires the phase11 dynamic-news schema and the existing outbox/settings migrations; the startup runner can install reviewed phase SQL only when explicitly enabled, and remains off by default. Existing static sources remain separate. Steam feed entries are not verified official patch notes, availability varies, and an already-dispatched message can race a disable/delete. Deleting an entry preserves outbox history and existing Discord messages. See [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) before deployment.
