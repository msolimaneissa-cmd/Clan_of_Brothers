<div align="center">

# Clan of Brothers

**بوت Discord لإدارة المجتمع، التفاعل، الغرف والفعاليات**

Python · discord.py · SQLite

[دليل الملفات](#دليل-الملفات) · [التشغيل](#التشغيل-والإعداد) · [الحالة والقيود](#الحالة-والقيود) · [التوثيق](#التوثيق) · [التغييرات](CHANGELOG.md)

</div>

> **حالة المشروع:** يحتوي المستودع على بوت قائم وميزات قيد الإعداد والمراجعة. وجود الأمر أو الزر في الكود لا يضمن عمله في سيرفرك، ولا يثبت دمج الكود نشره على الاستضافة. راجع [حالة التسليم](docs/DELIVERY_STATUS.md) قبل التشغيل أو التعديل.

## ماذا يحتوي البوت؟

- **المجتمع:** لوحات وتفعيل، ترحيب، رتب، دعوات، ملفات أعضاء ومستويات.
- **الغرف وصناع المحتوى:** غرف ألعاب وصوت، أدوات للستريمرز وإدارة قنواتهم.
- **الإدارة:** أوامر إشراف، إعداد هيكل السيرفر، مراجعة اللوحات، ومؤشرات صحة البوت.
- **الأنشطة:** XP، مهام، هدايا وفعاليات مجتمعية؛ `/receipts` يعرض لصاحب الطلب إيصالاته الخاصة فقط عند توفر الجداول.
- **المحتوى والنسخ:** توجد معاينات وسجلات وأدوات تجريبية؛ هذا لا يعني أن نشر الأخبار والعروض أو النسخ المشفّر جاهز للإنتاج.
  `/news_preview` يدعم `cs2` و`pubg-battlegrounds` و`apex-legends` و`overwatch-2` من عناوين Steam محددة فقط. الألعاب غير CS2 تتطلب اختيارها مسبقًا بـ`/content_game`؛ المعاينة خاصة ولا تنشر. لا تزال الإتاحة والدقة وروابط الوجهة غير متحققة مستقلًا.

القائمة تعريف بالأنظمة الموجودة في الكود، وليست شهادة بأن كل مساراتها مكتملة أو مختبرة حيًا. لا تتضمن دفعًا إلكترونيًا.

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
| [`requirements.txt`](requirements.txt) | مكتبات التشغيل الأساسية وإصداراتها. |
| [`assets/`](assets/) | الصور والخطوط والأصول؛ بعض صور `discord_portal/` مخصصة للهوية وليست كودًا. |

**ملفات مساندة — ليست ملفات اختبارات يمكن حذفها عشوائيًا:**

| المسار | دوره |
| --- | --- |
| [`db/schema.py`](db/schema.py) | تهيئة مخطط SQLite على اتصال يمرره المستدعي؛ ما زال `bot.py` يفتح القاعدة عند الاستيراد. |
| [`db/config_store.py`](db/config_store.py), [`db/staff_roles.py`](db/staff_roles.py), [`db/update_store.py`](db/update_store.py) | خدمات قاعدة البيانات للإعدادات، رتب الإدارة الموثوقة وسجل التحديثات. |
| [`db/backup.py`](db/backup.py) | مساعد النسخ القديم فقط؛ ليس نظام نسخ مشفّر معتمد للإنتاج. |
| [`db/receipts.py`](db/receipts.py) | قراءة محدودة لإيصالات صاحب الطلب فقط؛ لا تُنشئ الجداول أو تطبق ترحيلات. |
| [`db/ticket_summary.py`](db/ticket_summary.py) | قراءة سياق صاحب التذكرة في لقطة محلية للعرض الخاص بالطاقم. |
| `db/gifts.py` | خدمة معاملات هدايا XP بإيصال لكل تفاعل؛ تتطلب المخطط المقترح. |
| `db/xp.py` | عمليات XP ذرية مشتركة مع الهدايا؛ المسارات القديمة لم تُنقل كلها بعد. |
| `runtime_health.py` | قراءة أفضل ما يتاح من حدود واستهلاك ذاكرة cgroup. |
| `streamer_audit.py` | تدقيق محدود لسجلات صناع المحتوى. |
| `game_room_identity.py`, `game_room_reservations.py` | هوية الغرف وتقاريرها ومسار الحجز المقترح. |
| `panel_publish_store.py` | سجل محاولات نشر اللوحات. |
| `safe_source_fetch.py` | جلب محدود لمصادر المحتوى. |
| `content_validation.py`, `content_outbox.py`, `content_sync.py`, `content_publisher.py` | تحقق المحتوى وسجل النشر والمزامنة المحروسة. |
| `guild_content_settings.py`, `content_game_preferences.py` | إعدادات المحتوى وتفضيلات الألعاب. |
| `migration_readiness.py` | فحص جاهزية المخطط. |
| `migration_rehearsal.py` | تجربة ترحيل منفصلة على نسخة معزولة؛ ليست ترحيل إنتاج. |
| `backup_cli.py`, `encrypted_backup.py` | نموذج مستقل للنسخ المشفر، غير معتمد للإنتاج. |
| `requirements-backup.txt` | اعتماد اختياري لنموذج النسخ فقط. |
| [`migrations/`](migrations/) | SQL مقترح للمراجعة، لا يُطبّق تلقائيًا. |
| [`tests/`](tests/) | اختبارات ومحاكاة للتطوير، وليست نقطة تشغيل البوت. |
| [`docs/`](docs/) | الخطط والتقارير وأدلة التشغيل والقيود. |
| `.agents/skills/` | إرشادات مساعدة للتطوير؛ تحميلها تلقائيًا يعتمد على الأداة. |

ملفات Python المساندة في الجذر جزء من المشروع؛ بعضها يستورده البوت مباشرة حتى لو كانت الميزة التي تخدمها معطلة. **لا تحذفها ولا تنقلها منفردة من الاستضافة**؛ التحريك يتطلب تعديل الاستيراد ومسارات التشغيل والاختبارات وخطة نشر ورجوع. اختبارات `tests/` والتوثيق منفصلان عن نقطة التشغيل، لكن لا تعتمد على حذف أي مجلد لتقليل RAM: حجم الملفات على القرص ليس استهلاك الذاكرة.

## التشغيل والإعداد

### المتطلبات

- Python 3.12 خيار الاستضافة المقترح؛ متطلبات التشغيل المحددة في `requirements.txt`. لم يُتحقق من نسخة الاستضافة الفعلية أو الأداء تحت حمل حقيقي.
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
| `STRICT_GUILD_LOCK`, `ALLOWED_GUILD_IDS` | قفل السيرفرات مفعّل افتراضيًا؛ قائمة المسموح بها تشمل `PRIMARY_GUILD_ID` و`GUILD_ID` و`ALLOWED_GUILD_IDS` المفصولة بفواصل. راجعها قبل التشغيل: البوت قد يغادر سيرفرًا غير مسموح. |

يمكن إدخال الأسماء السابقة في لوحة الاستضافة أو ملف `.env` خاص في جذر المشروع بصيغة `NAME=value`، مثل `BOT_TIMEZONE=Africa/Cairo`. يقرأه `python-dotenv` عند استيراد الإعدادات، ومتغيرات البيئة الموجودة لها الأولوية. أي رقم غير صالح يوقف التحميل برسالة باسم المتغير؛ غياب المالك أو السيرفر الأساسي مع القفل يمنع الاتصال. هذا تغيير يلزم ضبطه قبل أي نشر. أضف التوكن محليًا فقط من لوحة Discord الآمنة، ولا ترفع ملف `.env`.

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

ملفات `migrations/phase*.sql` مقترحات يدوية، لا تُطبق عند التشغيل. على **قاعدة صناعية جديدة فقط** في بيئة معزولة، أنشئ ملفًا جديدًا ثم راجع السكربتات وطبّقها بالترتيب العددي داخل معاملات؛ phase1 ليست قابلة لإعادة التشغيل على نفس المخطط بلا مراجعة. المقترحات لا تُنشئ جداول البوت القديمة مثل `xp` أو `game_rooms`؛ يلزم إنشاء مخطط صناعي مماثل لاختبار المسارات كاملة. لا تطبقها على قاعدة حقيقية قبل فحص المخطط والبيانات والنسخة القابلة للاستعادة والموافقة. `phase6` مطلوب لإيصالات `/gift`، لكنه لا يهاجر البيانات القديمة ولا يجعل أثر Discord ذريًا مع SQLite.

مثال لتجربة المقترحات على ملف جديد مؤقت فقط، من نسخة معزولة للمشروع:

```bash
python - <<'PY'
import sqlite3, tempfile
from pathlib import Path
with tempfile.TemporaryDirectory(prefix='cb-migration-fixture-') as tmp:
    with sqlite3.connect(Path(tmp) / 'fixture.sqlite') as connection:
        for script in sorted(Path('migrations').glob('phase*.sql')):
            try:
                connection.executescript('BEGIN IMMEDIATE;\n' + script.read_text(encoding='utf-8') + '\nCOMMIT;')
            except sqlite3.Error:
                if connection.in_transaction:
                    connection.rollback()
                raise
        print('Synthetic proposals applied; integrity:', connection.execute('PRAGMA integrity_check').fetchone()[0])
PY
```

للاختبارات استخدم نسخة مشروع مؤقتة داخل حاوية أو chroot بلا شبكة ولا ملفات إنتاج، مع `DB_FILE` صريح داخلها؛ **الاستيراد يهيئ قاعدة البيانات**، وبعض الاختبارات تستعمل عمليات مستقلة، فلا تشغّلها من نسخة إنتاج. بعد تثبيت `requirements.txt` و`requirements-backup.txt` و`pytest` داخل البيئة المعزولة:

```bash
python -m pytest -q -p no:cacheprovider
```

لا تستخدم الأدلة المجمدة أو قاعدة فعلية كاختبار، ولا تعتبر نجاح الاختبارات محاكاةً للنشر الحي.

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
| حذف الغرف تلقائيًا | **معطّل** لحين اختبارات السلامة المطلوبة؛ الحذف اليدوي وبعض العمليات الأخرى قد تغيّر Discord. |
| النسخ القديم غير المشفّر | **معطّل**. نموذج النسخ المشفّر مستقل وتجريبي، وليس حل إنتاج معتمدًا أو بديلًا عن اختبار الاستعادة. |
| نشر لوحات جديدة / نشر العروض القديم | **معطّل افتراضيًا**؛ مراجعة اللوحات المسجلة قد تعدّلها عند الطلب أو بدء التشغيل. |
| حجز الغرف المحمي | غير مفعّل افتراضيًا؛ المراجعة والتوصيل مؤجلان. |
| نشر المحتوى المحروس | **متوقف افتراضيًا** ويتطلب تفعيلًا عامًا ولكل مصدر، ومخططات SQLite مقترحة؛ اختبار محلي فقط. |

آخر اختبار محلي معزول: 731 اختبارًا و115 اختبارًا فرعيًا على Python 3.11 باستخدام بيانات صناعية ومحاكاة. لم يحدث اختبار مباشر لـ Discord أو Bothosting أو تحقق من نشر النسخة أو استهلاكها تحت ضغط. لا ضمان لانعدام الأعطال أو اكتمال الأزرار. حالة التفاصيل قابلة للتغير؛ راجع [حالة التسليم](docs/DELIVERY_STATUS.md).

### نشر المحتوى المحروس | Guarded content

`CONTENT_AUTOPUBLISH_ENABLED=1` في `.env` أو بيئة التشغيل يفعّل مهمة المحتوى عند بدء البوت؛ الافتراضي وأي قيمة أخرى يبقيانها متوقفة. ضبط المفتاح وحده لا يكفي: يلزم إعداد قناة لكل مصدر عبر `/content_settings` ثم تفعيل المصدر صراحةً من نفس الأمر بواسطة الإدارة. لتوقيف مصدر استخدم `disable`؛ إعادة تعيين القناة توقفه أيضًا. لأخبار Steam اختر اللعبة بـ`/content_game`، واضبط وفعّل مصدرها المطابق. الألعاب المدعومة هي `cs2` و`pubg-battlegrounds` و`apex-legends` و`overwatch-2`. الخيارات الأخرى لا تُجلب تلقائيًا. لا تغيّر `.env` أو تفعّل النشر على الإنتاج قبل مراجعة الخطة.

المهمة كل 30 دقيقة وتنشر بحد أقصى 3 رسائل جديدة لكل سيرفر في الدورة، وتراجع الرسائل المسجّلة وتعدّلها في مكانها فقط إذا تطابق المعرّف والقناة والمؤلف والعلامة. الحجوزات قبل الإرسال؛ نتيجة الإرسال المجهولة أو فشل تسجيلها تبقى معلّقة للمراجعة، بلا إعادة إرسال أو حذف تلقائي. لا توجد أداة تلقائية لتسوية الحالات المجهولة؛ مراجعة Discord والسجل يدويًا لازمة. فحص القناة والصلاحيات يعتمد على cache، وSQLite وDiscord ليسا معاملة واحدة. السجلات والرسائل القديمة غير المسجلة في outbox لا تُكتشف تلقائيًا وقد تتكرر؛ راجعها قبل التفعيل. محتوى المصادر والروابط وأسعار العروض غير متحقق منها مستقلاً، ولا ضمان لصلاحية العرض أو خلوه من رسوم. الإشارات معطّلة. هذا المسار اختُبر بمحاكاة فقط ولم يُتحقق منه على Discord حيًا.

يعتمد المسار على phase 3 و4 و5 من `migrations/`؛ لا يطبق أي ترحيل تلقائيًا. راجع توافق المخطط وخذ نسخة قابلة للاستعادة وجرّب خطة الترحيل قبل الإنتاج. مسارات تنظيف الغرف والحجز وLFG ليست ضمن هذا التغيير.

## التوثيق

- [حالة التسليم والميزات الناقصة](docs/DELIVERY_STATUS.md)
- [خطة ترقية السيرفر](docs/SERVER_UPGRADE_PLAN.md)
- [الجرد المتوقع من الكود](docs/SERVER_EXPECTED_INVENTORY.md)
- [سجل العمل والقرارات](docs/AGENT_WORKBOARD.md)
- [دليل نموذج النسخ المشفر وحدوده](docs/OFFLINE_BACKUP_GUIDE.md)
- [سجل التغييرات](CHANGELOG.md)

زر **ملخص العضو / Staff Summary** في تذكرة الدعم يعيد فحص صلاحية الطاقم عند الضغط، ويعرض المستوى والتفعيل وعدد التحذيرات وتسجيل الستريمر في رد خاص مؤقت فقط. حالة التفعيل قد تكون غير معروفة إذا لم تتوفر بيانات العضو أو الرتبة في ذاكرة البوت؛ تعذّر قراءة البيانات لا ينشر الملخص. الزر يظهر على التذاكر الجديدة؛ تسجيل العرض بعد إعادة التشغيل لا يضيفه تلقائيًا للرسائل القديمة؛ التحقق محلي بمحاكاة Discord فقط، ولم يُختبر على سيرفر حي.

`/receipts` خاص بصاحب الطلب وفي السيرفر فقط، ويعرض آخر 10 إيصالات هدايا وزينة مرتبة بمعرّف التفاعل. سعر الزينة المعروض هو المسجّل وليس بالضرورة المبلغ المخصوم؛ السجل ليس كشف حساب كاملًا، وقد يُمسح مع `/wipe`. يعتمد على `phase6` و`phase7` ويفشل بأمان عند غيابهما؛ لا يطبّق أي ترحيل. اختبار محلي فقط.

**تنبيه:** مسار `/gift` الجديد يتطلب جدول `gift_transfers` من الترحيل اليدوي `phase6_gift_transfers.sql`؛ بدونه يفشل مغلقًا ولا يُنقل XP. الإيصال يمنع تكرار نفس معرف التفاعل فقط، لا طلبًا جديدًا بعد رد مفقود. تحديث رتب Discord بعد تثبيت المعاملة منفصل وقد يفشل. لم يختبر المسار حيًا؛ راجع [سجل العمل](docs/AGENT_WORKBOARD.md) قبل أي نشر أو ترحيل.

## للمساهمين

حافظ على أسماء الرتب والقنوات وواجهات الأزرار القائمة دون تغيير غير مدروس. لا تستخدم بيانات فعلية أو أدلة مجمدة للاختبارات؛ `bot.py` يفتح قاعدة SQLite عند الاستيراد، لذلك يلزم عزل العملية وتعيين `DB_FILE` لمسار صناعي آمن قبل الاستيراد، وليس تشغيل الاختبارات عشوائيًا على الاستضافة. لا تضع أسرارًا أو قواعد حقيقية في Git. عند أي تغيير حدّث `CHANGELOG.md` وراجع هذا الدليل وحالة التسليم إن تغيّر السلوك أو الإعداد أو الحدود، وميّز الاختبار المحلي عن التحقق الحي. قالب طلب التغيير يذكّر بذلك، لكنه لا يضمن تحديث التوثيق تلقائيًا.

تستخدم مسارات XP المشمولة معاملات SQLite متسلسلة، وتربط مشتريات الزينة إيصالاتها بمعرف التفاعل. `/salute` لا يمنح XP مباشرة، ومكافأة MVP الحالية ليست XP. تحديد الدعوة من Discord قد يظل غير مؤكد؛ استعادة حجز الرومات الآمنة مؤجلة.

### حالة ترحيل إيصالات XP (مقترح يدوي)
`migrations/phase7_xp_receipts_and_epoch.sql` ضروري لإيصالات الزينة وعلامة المسح، بالإضافة إلى phase 6 للهدية. بدونه تتوقف معاملات الهدية والزينة و`/daily` والمهام والترحيب والتعريف ومكافأة wildcard عن العمل بأمان؛ لا يُطبّق تلقائيًا. أوقف النسخ القديمة، وراجع خطة الترحيل وخذ نسخة احتياطية قابلة للاستعادة وجرّبها قبل أي موافقة على الإنتاج. علامة المسح تعتمد على دقة ساعة المضيف مقارنةً بـDiscord ولا تمنع كل أحداث الخبرة الخلفية؛ حذف Discord وقاعدة البيانات ليس معاملة واحدة. التفاصيل والاختبارات في `docs/AGENT_WORKBOARD.md`.

تحديث علامة المسح: تُستخدم القيمة الأكبر من ساعة المضيف وتوقيتَي أمر `/wipe` وتأكيده من Discord. هذا يحمي حتى توقيت التأكيد، لكنه لا يثبت منع التفاعلات التي تبدأ بعد التأكيد وقبل إتمام المسح إذا كانت ساعة المضيف متأخرة.

> **استعادة حجز الغرف:** `/game_room_recover` أداة طوارئ للمالك أو الأدمن المعتمد، مع فحص Discord حي وتأكيد وتدقيق داخل SQLite. لا تعمل إلا في وضع الحجز المحمي (المعطّل افتراضيًا) وبعد مراجعة الترحيل اليدوي `phase8_room_recovery.sql`. ترفض الحجز الحديث أو غير المحمي، وأي إنشاء بدأ إرساله أو نتيجته مجهولة؛ لا يكفي مرور الوقت أو غياب الروم من الكاش. فحص الأسماء لا يثبت غياب غرفة أُعيدت تسميتها، وDiscord وSQLite ليسا معاملة واحدة.

### Panels implementation

Panel role-selection views, synchronization, bounded audit/recovery and gated publication live in [`cogs/panels.py`](cogs/panels.py); transactional publication reservations are in [`panel_publish_store.py`](panel_publish_store.py). New panel publication remains disabled by default. An uncertain send remains pending for manual review, and audit results cover only bounded, visible history; they do not prove a panel is absent throughout Discord. See [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) for current verification and limitations.

### Rooms implementation

Smart rooms, temporary voices, game rooms and admin room controls are implemented in [`cogs/rooms.py`](cogs/rooms.py), with the optional transactional game-room reservation primitives in [`game_room_reservations.py`](game_room_reservations.py). Automatic cleanup, reservation-backed creation and backfill remain disabled by default. Recovery and Discord/SQLite boundaries have important limitations; see [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) before considering rollout.

### Streamers and content

Streamer live selection, polling and notifications are in [`cogs/streamers.py`](cogs/streamers.py); content previews, settings, outbox audit and legacy free-game helpers are in [`cogs/content.py`](cogs/content.py). Content previews use [`safe_source_fetch.py`](safe_source_fetch.py) and [`content_validation.py`](content_validation.py); [`content_sync.py`](content_sync.py) remains an unwired tracked-edit primitive. Legacy free-game publishing stays disabled; streamer polling retains its existing behavior. See [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) for safety limitations and offline verification.

### Moderation and security

Moderation commands, profanity strikes, trap alerts, Anti-Nuke, raid/spam detection and lockdown are implemented in [`cogs/moderation.py`](cogs/moderation.py); event dispatch and trusted-role services remain in `bot.py`. These protections can change Discord permissions and punish members, and their behavior has not been verified on a live server. See [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) for the existing partial-failure and automatic-release limitations.

### Community, invites and welcome

Welcome and invite cards/tracking, greeting rewards, suggestion views and quick guides are implemented in [`cogs/community.py`](cogs/community.py); XP awards use [`db/xp_actions.py`](db/xp_actions.py). Invite attribution relies on visible Discord data and cached snapshots, not guaranteed identification. Media-host checks apply to configured media-only channels, not universally to suggestions; see [`docs/AGENT_WORKBOARD.md`](docs/AGENT_WORKBOARD.md) for limitations and offline verification.
