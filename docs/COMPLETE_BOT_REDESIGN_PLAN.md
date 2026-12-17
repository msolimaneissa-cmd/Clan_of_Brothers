# الخطة الموحدة لإعادة تصميم Clan of Brothers ونقله تقنيًا

**الحالة:** وثيقة مراجعة موحدة؛ لا تعني تنفيذ تغييرات على البوت أو قاعدة البيانات أو سيرفر Discord أو الاستضافة.
**المحتوى المدمج:** إعادة تصميم الأنظمة + لوحة الويب + جرد الرتب والقنوات والغرف والإعدادات + مسار نقل Python إلى Rust + الأداء والاختبارات والبيانات والتشغيل. هذه هي الوثيقة الأساسية لمراجعة المالك؛ `RUST_MIGRATION_PLAN.md` يبقى مرجعًا تفصيليًا داعمًا ولا يُتبع كخطة منفصلة متعارضة.
**مرجع الكود:** المستودع كما هو على الفرع الحالي المبني من `bd08fd6`; أرقام الملفات أدناه جرد للمستودع، لا لقطة مباشرة من سيرفر Discord.
**مراجع التنفيذ الحالية:** `bot.py`, `config.py`, `settings.py`, `main.py`, `cogs/`, `db/`, `migrations/`, `.env.example`, والاختبارات.

> **حدود مهمة:** لا يحتوي المستودع على snapshot حيّ من Discord ولا على قيم `.env` الخاصة بالاستضافة. لذلك تميّز الخطة بين **القيم الافتراضية/المخططة في الكود** و**الحالة الفعلية الحالية في السيرفر**. أسماء القنوات والأدوار أدناه هي الخطة الحالية في الكود، وليست ادعاءً بأننا قرأنا كل ID أو permission overwrite حيّ. جرد الحالة الحية خطوة قراءة فقط قبل التنفيذ؛ لا نخمن القيم ولا نغيّرها تلقائيًا.

---

## 1. القرار المنتجّي والنتيجة المطلوبة

إعادة التصميم تشمل المنتج كله، لا مجرد استبدال Python بـ Rust. الناتج المستهدف:

1. بوت Clan of Brothers بجميع أنظمته الحالية، بعد جرد كل أمر وحدث ومكوّن دائم ومهمة مجدولة وجدول بيانات وفلاج.
2. لوحة ويب عربية متجاوبة، للمؤسس والإدارة، على **نفس deployment/المضيف الحالي** متى سمحت خصائص الخطة وسياسة BotHosting.
3. إمكان تعديل أسماء الرتب والفئات والقنوات والرومات وقوالب أسماء الغرف من اللوحة، دون اعتماد المنطق على الاسم بدل Discord ID.
4. ظهور الإعدادات المهمة في مكان موحد، مع معاينة وتأكيد وتسجيل تدقيق، وتقسيم واضح بين الإعدادات الآمنة والحساسة والمعطلة افتراضيًا.
5. الحفاظ على قاعدة البيانات الحالية والميزات وسلوك الصلاحيات والهوية البصرية إلى أن يعتمد المالك تغييرًا منفصلًا.
6. إثبات القدرة على التشغيل الآمن والويب المباشر على الاستضافة الحالية قبل نشر الواجهة للعامة.

### مبادئ غير قابلة للتفاوض

- أقل صلاحية؛ لا منح `Administrator` للبوت أو للإدارة كحل سهل.
- لا حذف لميزة أو سجل أو رمز من الرموز التسعة؛ لا حذف أو استبدال شعار Clan of Brothers `assets/cb_logo.png`.
- لا حذف أو نقل أعضاء بين قنوات كأثر جانبي لإعادة تنظيم بنية السيرفر.
- لا يُحذف فويس متقاعد إلا بعد إثبات خلوّه؛ عدم القدرة على معرفة أعضائه **لا يساوي** أنه فارغ.
- لا تغيير في SQLite schema، مفاتيح التخزين، اقتصاد XP، صلاحيات، intents، أو أي feature flag غير مفعّل دون موافقة ومراجعة مستقلة.
- تغيير اسم مورد لا يغيّر ID ولا ينشئ موردًا مكررًا ولا ينقل الأعضاء أو الرسائل.
- لا تشغيل نسختين إنتاجيتين على توكن Discord نفسه.
- لا إرسال أسرار أو قاعدة إنتاج أو بيانات أعضاء حقيقية إلى المستودع أو الاختبارات.

---

## 2. ما يثبته جرد المستودع حتى الآن

- **224 ملف Python** بالمستودع، و**13 Cog** في `cogs/`، و**37 وحدة DB**، و**141 ملف اختبار**، و**19 ملف SQL migration**.
- `bot.py` نحو **10,594 سطرًا**، و`config.py` نحو **1,717 سطرًا**. توجد بنية خدمة وتخزين منفصلة جزئيًا، لكن نقطة تسجيل الميزات ما زالت مركزية في `bot.py`.
- لا تعتمد الواجهة المقترحة على أسماء ثابتة فقط: الكود لديه IDs محفوظة لبعض الموارد/الأدوار، وأسماء افتراضية وخرائط إعادة تسمية قديمة. إعادة التصميم توحّد ذلك إلى سجل موارد معرّف بـ Discord IDs.
- قاعدة البيانات SQLite، تستخدم WAL و`busy_timeout`، مع اتصال مشترك وقفل تسلسلي في المسار القديم، واتصالات قصيرة أخرى لبعض العمليات. ملف DB الافتراضي `clan_brothers.db`؛ المسار قابل للتحديد بـ `DB_FILE`.
- هناك آليات قائمة للـ preview، update preflight، role/channel reconciliation، panel fingerprint/recovery، room intent/recovery، معاملات XP، outbox للمحتوى، وسجلات idempotency. الخطة تستثمرها وتوحّدها بدل بناء بدائل متعارضة.
- آخر خط أساس معروف في مراجعة التغييرات السابقة: **1440 اختبارًا ناجحًا و128 subtests**. يُعاد تشغيل كامل suite على هذا الفرع قبل أي تغيير runtime ويُثبت SHA الناتج في سجل baseline.

### معلومات لا نستطيع استنتاجها من المستودع وحده

- IDs الفعلية للسيرفر والأدوار والفئات والقنوات والرسائل والـwebhooks.
- القيم الحالية لكل `permission overwrite` على Discord، حالة كل غرفة ديناميكية، ترتيب الأدوار الفعلي، وأي مورد أنشأه مشرف يدويًا.
- القيم الحقيقية في لوحة BotHosting أو متغيرات `.env`؛ لا تُقرأ أو تُنسخ إلى الخطة.
- إعداد HTTPS/النطاق على BotHosting. صورة `Network ports` تظهر منفذًا عامًا واحدًا مخصصًا، لكنها لا تثبت دعم TLS أو OAuth callback.

**المخرج المطلوب في المرحلة 0:** تقرير snapshot من مصدر موثوق، مع IDs وحقول غير سرية، ومقارنة code defaults / database / live Discord. أي اختلاف يبقى `needs_review` ولا يُصلح تلقائيًا.

---

## 3. البنية الحالية ومخطط إعادة التصميم

### 3.1 الوضع الحالي

- `main.py`: مشرف بدء التشغيل، قفل نسخة واحدة، إعادة تشغيل بتراجع أسي في وضع supervisor، وإيقاف عند SIGTERM.
- `bot.py`: Discord Gateway، تسجيل slash commands/intents، ربط Cogs، وظائف مشتركة، SQLite runtime، بعض الأنظمة والمهام الدورية.
- `config.py`: الأسماء، الثيمات، السياسات والقيم الثابتة، نصوص اللوحات، الحدود، قوائم الألعاب والجنسيات، وخيارات بيئية.
- `settings.py`: تحميل البيئة والتحقق من IDs والقيم العددية وبوابة startup.
- `cogs/`: 13 وحدات منتج: admin, community, content, moderation, panels, profile_leaderboard, rooms, shop, social, streamers, tickets, verification, welcome_preview.
- `db/` و`migrations/`: الجداول، المخازن، معاملات المجال، outbox، audits، intent ledgers، وإصدارات الترحيل.
- `runtime_health.py`, `runtime_logging.py`, `runtime_cache.py`: صحة التشغيل، redaction/logging، وحدود الكاش والأقفال.

### 3.2 الهدف المعماري

```text
Browser (HTTPS)
  └─ لوحة ويب عربية (static UI)
      └─ API داخل backend الموثوق على نفس deployment/المضيف
          ├─ AuthN: Discord OAuth2 / جلسة آمنة
          ├─ AuthZ: Founder + صلاحيات إدارة حسب النظام والفعل
          ├─ Application services: معاينة/تأكيد/تدقيق/تراجع
          ├─ Discord adapter: Gateway وREST من البوت فقط
          └─ Storage: SQLite الحالية عبر طبقة وصول واحدة

Discord Gateway (outbound connection) ─┘
```

- المتصفح لا يفتح SQLite مباشرة ولا يحمل `DISCORD_TOKEN` أو OAuth client secret.
- يحدد PoC هل يخدم تطبيق الويب من عملية البوت نفسها (الخيار الأقل تعقيدًا مع منفذ واحد) أو خدمة إضافية على المضيف. لا يُستخدم reverse proxy أو tunnel على الاستضافة الحالية لأنها صرّحت بمنعهما.
- وجود منفذ عام لا يكفي: يجب أن ينجح اختبار HTTPS/TLS وdomain/redirect URI وسياسة الخدمة المباشرة. إذا تعذّر ذلك، لا نعرض لوحة إدارة عامة على HTTP غير مشفر.
- يجب أن تتعايش خدمة HTTP مع Gateway وjobs ضمن موارد BotHosting المحدودة دون event-loop blocking، وبلا عملية ثانية غير مدارة.
- الواجهة لا تملك سرًا ثابتًا؛ كل إجراء يعاد التحقق من صلاحية المستخدم في backend عند التنفيذ، حتى لو أُخفي الزر في المتصفح.

### 3.3 المسارات المقترحة للـ web router

المسارات التالية تصميم مبدئي قابل للتعديل بعد PoC؛ كل endpoints إدارية تتطلب جلسة وصلاحية:

| المسار | الاستخدام | الوصول |
|---|---|--- |
| `/` أو `/dashboard` | ملخص الأنظمة وحالة البوت | Founder / Admin مع جلسة |
| `/login/discord` | بدء OAuth2 مع `state` وPKCE إن دعمته المكتبة | عام، دون بيانات حساسة |
| `/auth/discord/callback` | التحقق من redirect/state وإنشاء جلسة | callback فقط |
| `/api/v1/me` | هوية المستخدم والأدوار المسموحة | جلسة صالحة |
| `/api/v1/overview` | صحة النظام والتنبيهات الآمنة | حسب التفويض |
| `/api/v1/guild/structure` | snapshot IDs/أسماء/أنواع/ترتيب/صلاحيات مختارة | Founder / Admin حسب القسم |
| `/api/v1/changes/preview` | مقارنة القيمة القديمة والجديدة وأثرها | حسب الصلاحية |
| `/api/v1/changes/{id}/confirm` | تنفيذ معاينة غير منتهية بعد تأكيد | الصلاحية نفسها وقت التنفيذ |
| `/api/v1/audit` | سجل تغييرات اللوحة | Founder، أو Admin مفوض محدود |
| `/api/v1/rooms/*` | غرف اللعبة/الترفيه: معاينة/إدارة مسموحة | حسب نطاق الغرف |
| `/api/v1/settings/*` | إعدادات runtime المخزنة في DB | حسب المجال |
| `/api/v1/health` | health check غير كاشف للأسرار | خاص بالاستضافة أو محدود |

- API لا يقبل اسم مورد وحده؛ يتطلب ID من snapshot حديث وسياق guild.
- تغيير المورد يحتاج revision/expected state لمنع تطبيق نموذج قديم بعد تغير الحالة.
- كلمات المرور/الرموز لا تظهر في GET أو logs، ولا يمكن استعادتها من لوحة التحكم.
- إدخال HTTP مباشر من الإنترنت يخضع لتحديد المعدل، حد حجم الطلب، CORS مقيد لنفس origin، CSRF للطلبات المغيرة، جلسات `Secure`, `HttpOnly`, `SameSite`, ومدة انتهاء.

---

## 4. خريطة أنظمة البوت — As-Is ثم Target

| الوحدة الحالية | الموجود الذي يدخل الجرد وإعادة التصميم |
|---|--- |
| `cogs/admin.py` | update/setup preflight، control registry، health/report، operations summary، backups، wipe والتأكيدات الخطرة |
| `cogs/community.py` | help، التعارف/المجتمع، الدعوات الشخصية وإسناد الدعوات/المكافآت |
| `cogs/content.py` | إعداد مصادر ووجهات المحتوى، previews/audit، outbox publisher، subscriptions وjobs |
| `cogs/moderation.py` | إنذارات/عقوبات، raid/lockdown، permission fixes، الفلاتر والـanti-nuke |
| `cogs/panels.py` | نشر/upsert اللوحات، role panels، audit/recovery، fingerprints والـpersistent views |
| `cogs/profile_leaderboard.py` | بروفايل ومستويات وترتيب، views وتجميع الإحصاءات |
| `cogs/rooms.py` | temp/smart/game rooms، owner states، reservation/recovery/cleanup، LFG والنقل الإداري |
| `cogs/shop.py` | الخدمات والصفقات والتذاكر والتقييمات والـattempt controls |
| `cogs/social.py` | XP extras/quests، voice sessions، salute/gift/cosmetics، when/whenis، games/sticky/after-action |
| `cogs/streamers.py` | تسجيل ومزامنة حسابات creators، فحص البث، القنوات والتدقيق |
| `cogs/tickets.py` | ticket workflows، streamer/role applications، approvals/closures/transcripts/ratings |
| `cogs/verification.py` | CAPTCHA، lockout، verified gating، persistent verification UI |
| `cogs/welcome_preview.py` | testwelcome previews، themes/styles؛ لا نشر فعلي من preview |
| `bot.py` | core events/intents/XP/profile/setup/presence/mvp/welcome/permissions/cog wiring وبعض tasks |
| `config.py` | defaults، role/channel catalogue، security policy، texts، games/countries/platforms، limits/flags |
| `db/*`, `migrations/*` | source of truth للتخزين/transactions/intent ledgers/schema history |

تُراجع التفاصيل الوظيفية بكل ملف، ولا يعتبر اسم Cog حصرًا لحدود النظام؛ feature matrix يربط callsites بين أكثر من ملف.

### 4.1 التشغيل والتهيئة

**الموجود:** single-instance lock عبر `fcntl` متى توفر، supervisor مع تأخير إعادة تشغيل 5→10→20… حتى 60 ثانية، تصفير التأخير بعد 300 ثانية تشغيل، direct single-process عبر `CB_SINGLE_PROCESS=1`، graceful stop، startup validation للمالك والسيرفر.

**التصميم:** صفحة صحة/عمليات في لوحة الويب تشمل uptime، حالة Gateway/reconnect، المهام النشطة/المعطلة، زمن DB، إصدار schema، والذاكرة؛ لا تعرض token أو محتوى سري. تبديل إعداد يتطلب restart يظهر كمقترح pending، وليس تغييرًا وهميًا.

### 4.2 الدخول والتحقق والترحيب

**الموجود:** CAPTCHA صورة من 5 رموز؛ صلاحية التحدي 120 ثانية، تهدئة إصدار 5 ثوانٍ، lockout 600 ثانية، حد 2048 حالة process-local، lockout محفوظ في guild config؛ مستوى التحقق الحالي `medium`، ويستخدم Discord onboarding/Email/account-age checks حسب إعداد التطبيق. زر التفعيل والرتب والرسائل الدائمة مسجلة.

**في اللوحة:** إعدادات قناة الدخول وVerified role ومدة CAPTCHA وحدود lockout (Founder-only للتغيير الأمني)، إحصاءات إجمالية لا تكشف أكواد CAPTCHA، وآخر أخطاء التحقق. إجراء فك lockout يجب أن يكون مدققًا ومقيدًا.

**قبول:** لا قبول لعضو دون completion الحالي، stale modal لا يمنح رتبة، التحدي لا يتكرر/ينكشف، فشل الصورة أو DB يفشل مغلقًا بأمان، ولا يُسجل الكود.

### 4.3 إعداد السيرفر والرتب والقنوات والصلاحيات

**الموجود:** `/setup` يبدأ بمعاينة ثم تأكيد، `/update` متعدد النطاقات ويبدأ بالمعاينة، `/fixperms` لإصلاح permissions/specs دون إعادة تسمية، `managerooms` لأعمال إدارة الموارد، protected-role IDs لبعض الرتب، role registry، idempotent resource reconciliation، migration للقديم مع الحفاظ على IDs والسجل متى أمكن.

**في اللوحة:** شجرة موارد تعرض الفئات والقنوات والرتب كـIDs ثابتة + الاسم + النوع + topic + slowmode + parent + position + overwrites المقروءة + آخر sync. أدوات:
- تعديل اسم/وصف/slowmode منفصلة عن صلاحيات القناة.
- نقل ترتيب مورد فقط بعد معاينة الأثر، لا نقل عضو أو قناة مغلقة تلقائيًا.
- تعديل permission overwrite كعملية عالية الخطورة مستقلة، يعرض قبل/بعد لكل target ويحتاج Founder أو تفويض خاص.
- مقارنة live مع desired config؛ تصنيف: مطابق، اختلاف، مورد إضافي، مورد ناقص، أو مجهول.
- تصدير تقرير JSON منقح للمالك، واستعادة محدودة فقط إذا ظل المورد والحالة السابقة معروفين.

### 4.4 الإشراف والأمان

**الموجود:** تحذير/عرض/حذف إنذار، mute/unmute، kick/ban، clear، lock/unlock، slowmode، raid mode، lockdown watchdog، profanity ladder، anti-spam، link/scam/invite guards، anti-nuke عبر audit log، ومخارج سجلات العقوبة والسيرفر.

**قيم معروفة في `config.py`:**
- الرسائل السريعة: 5 رسائل/4 ثوانٍ؛ تكرار الرسالة 3 مرات؛ تكرار cross-channel في 3 قنوات/20 ثانية.
- حد الرسالة العادية: 18 سطرًا و1400 حرف؛ 3 mentions مسموحة، 4+ مخالفة.
- تصعيد spam: 10 دقائق ثم 60 دقيقة ثم ban عند strike 3؛ بعض رسائل flooding لها حد مستقل، فيوثق القرار النهائي من اختبارات السلوك قبل جمع الإعدادات في UI.
- حالة طوارئ mass-spam: 3 مهاجمين/15 ثانية؛ فك تلقائي بعد 900 ثانية هدوء.
- raid انضمام: 6 أعضاء/15 ثانية، الحساب أقل من 7 أيام يُعامل كمشبوه أثناء الطوارئ، timeout حتى 24 ساعة مع مراجعة بشرية.
- anti-nuke: عمليتان بنيويتان/30 ثانية؛ 5 عمليات kick/ban/60 ثانية؛ escalation الحالي يشمل سحب رتب/timeout 7 أيام وإشعار المالك حسب مسار الحماية.
- تكرار رابط invite خلال 3600 ثانية يفعّل timeout 24 ساعة؛ scam strike window أسبوع وtimeout 24 ساعة للمخالفة التالية.
- profanity: أول timeout دقيقتين، decay بعد 7 أيام، strike 4 يسحب Verified؛ السلم 2m/15m/60m/1d/3d/7d.
- فلتر caps عند نسبة 0.72 وبعد 14 حرفًا؛ حد emoji 12. وسائط تسمح domains/extensions محددة بالكود.
- القوائم النصية كاملة في `config.py` وتشمل profanity Arabic substring/whole-word، English/Franco-Arabic ولغات متعددة/كتابة Cyrillic، scam/invite patterns، media domains/extensions، وقواعد تطبيع المحتوى. في مرحلة الجرد تُسجل أسماء كل مجموعة وعدد عناصرها وhash لمصدرها واختبارات false-positive؛ تُنقل حرفيًا ولا تُختصر أو تحذف من الخطة التنفيذية.

**في اللوحة:** إظهار المستوى الحالي لكل حماية، حالة lockdown، السبب والمدة المتبقية، وعدد حالات مجمعة. تغيير الحدود ليس مفتاح تشغيل عاديًا: يحتاج preview لأثره واختبارًا منفصلًا. ما يمنع mass-ping ورفع الامتيازات لا يمكن إيقافه من واجهة Admin عادية.

### 4.5 الغرف الصوتية واللعب والترفيه (تفصيل خاص)

المشروع يحتوي أكثر من مسار غرف، ولا يجوز جمعهم على أنهم ميزة واحدة:

#### أ. الثابت المخطط

- القناتان الثابتتان من نوع voice حسب `PLAN_VOICE_CHANNELS`: `👥・الأعضاء` (قناة عدّاد/إحصاء) و`🔇・الغياب` (AFK).
- أسماء legacy ثابتة معروفة في الكود: `🔊・general-voice`, `🎧・community-voice`, `🎧・gaming-lobby`, `🔊・staff-voice`. تعليق الكود يصفها كقنوات قديمة مرشحة لتنظيف `/update`، لكن لا تُحذف في إعادة التصميم تلقائيًا. تجميع IDs والحالة وعدد الموجودين أولًا؛ لا حذف ما لم تثبت خلوّها وموافقة منفصلة.
- لا توجد قناة ثابتة واحدة join-to-create للصوت: مدخل الألعاب نصي `🎮・غرف-الألعاب`، ومدخل الترفيه نصي `🏠・غرف-التجمع`.

#### ب. Smart Rooms (دردشة/سينما/ترفيه)

- الأنواع المعروفة: Hangout (`💬`, اسم `دردشة`) وCinema (`🎬`, اسم `سينما`)، مع بطاقة ولوحة ومالك، وقد تكون الغرفة مجموعة قنوات صوتية مرتبطة بفئة.
- الحدود: فارغ 10 ثوانٍ، روم لم يدخلها أحد تُراجع/تنتهي بعد 90 ثانية، cooldown إنشاء 45 ثانية، روم واحدة لكل مالك، حد 12 نشطة.
- حجم السكواد حسب اللعبة: Valorant 5، PUBG Mobile 4، Call of Duty 4، GTA V 8، EA Sports FC 2، Fortnite 4، Free Fire 4، Minecraft 8، Rocket League 3، League of Legends 5؛ يحتفظ التوافق بأسماء uppercase القديمة.
- خصائص الكائن المخزنة: guild/category/chat/voice IDs، owner ID، kind/game، limit، locked، peak، card ID، created_at.
- لا يغيّر المستخدم المالك بإعادة تسمية القناة؛ الملكية بالـID المسجل.

#### ج. غرف الألعاب الديناميكية

- دورة حياة مقترحة في الكود: reservation/intent → إنشاء Discord voice + built-in text / overwrites → تسجيل ID وowner → تحكم `gameroom` → cleanup/recovery.
- حالات الحماية: empty grace 10s، abandoned room 90s إذا لم يدخل أحد، cooldown إنشاء 15s، knock 45s، announce/call 300s، إعادة تسمية بحد 2 خلال 600s، غرفة نشطة واحدة لكل مالك عبر الأنظمة.
- السقوف: حد تطبيقي 400، حد Discord العام المذكور بالكود 500، إبقاء 25 قناة احتياطًا للخدمة/الإدارة.
- الأنماط: `general` عام/حد اللعبة، `squad` حد اللعبة، `trio` 3، `duo` 2، `solo` 1 ومقفول افتراضيًا. presets للحالة: احتياج لاعبين، لعب ودي، سولو، مايك إجباري، تدريب ومنافسة.
- أنشطة Discord المتاحة: YouTube Together، Gartic Phone، Chess، Sketch Heads، Putt Party، Letter League (مع application IDs الحالية في `config.py`).
- قائمة الألعاب الأساسية 10 مع أسماء/أيقونات في §6؛ aliases تشمل CS2, Apex, Overwatch 2, Roblox لأن Presence قد يذكرها رغم أنها ليست في قائمة أدوار الألعاب.
- إعدادات حالية `GAME_ROOM_RESERVATIONS_ENABLED`, `GAME_ROOM_CLEANUP_ENABLED`, `AUTO_ROOM_CLEANUP_ENABLED`, `GAME_ROOM_BACKFILL_ENABLED`, `LFG_NOTIFICATIONS_ENABLED` افتراضيها 0؛ لا تفعيلها تلقائيًا بسبب وجود كود.
- سجل الحجز لا ينتهي تلقائيًا عند نتيجة Discord مبهمة؛ `unknown` يوقف المحاولة ويتطلب فحصًا يدويًا. لا إعادة محاولة تلقائية قد تنشئ غرفة مكررة.

#### د. حالات إلزامية للغرف وواجهة إدارتها

- كل غرفة تعرض: ID، النوع، اللعبة، المالك، category/voice/text IDs، الحد، lock، الأعضاء الحاضرون (إذا كانت نتيجة Discord حديثة وموثوقة)، الحالة، وقت الإنشاء، intent/cleanup الجاري.
- حالات الأعضاء `unknown`, cache miss, timeout أو gateway unavailable ليست دليل فراغ ولا تسمح بالحذف.
- لا فصل عضو أو نقل جماعي نتيجة rename أو تصحيح بنيوي. عمليات النقل `/move` و`/move_all` تبقى منفصلة، بصلاحية وسجل ومراجعة.
- لوحة Founder تتيح معاينة rename/template/limit/lock حسب حالة الميزة؛ الحذف والاسترداد يتطلبان سببًا وتأكيدًا ثنائيًا وقراءة مباشرة من Discord قبل التنفيذ.
- استعادة غرفة مجهولة لا تنفذ create مرة أخرى حتى يتم إثبات غياب القناة من Discord ومراجعة الـintent.

### 4.6 XP، اليوميات، المستويات، الدعوات، والميزات الاجتماعية

**قيم progression:** XP المستوى `100 × n²` في الإعداد الأساسي؛ chat cooldown 60s، voice sampling 60s، XP عشوائي 4–9، intro مكافأته 50، daily base 30 + 15 لكل streak مع سقف 150.

| رتبة مستوى | المستوى العادي | بديل المستوى + مدة/ستريك |
|---|---:|--- |
| لاعب Gamer | 0 | فوري بعد التفعيل |
| متفاعل Active | 5 | 3 + 7 أيام بالسيرفر/ستريك 5 |
| محترف Veteran | 10 | 8 + 14 يومًا/ستريك 10 |
| أخ Brotherhood | 18 | 15 + 30 يومًا/ستريك 15 |
| أسطورة Legend | 30 | 25 + 60 يومًا/ستريك 25 |

**الأنظمة الاجتماعية:** /daily, /quests, /profile, /leaderboard (all/month/week), /salute (15+ دقيقة لعب مشتركة؛ 3 أسبوعيًا؛ منع تكرار نفس الثنائي 30 يومًا)، /squad (وقت اللعب المشترك للعضو نفسه)، /when و/whenis، wildcard وSpy games، after-action card، حفظ رسالة/بلاغ سياقيًا.

**الاقتصاد الاجتماعي:** إطارات Gold مجانية، RGB 500، Fire 450، Cyan 400، Purple 450؛ streak shield 300؛ custom title 400؛ gift 5% tax، حدود الإهداء اليومي 2000، مبلغ الأمر 50–2000؛ receipts لكل شراء/إهداء، wipe epoch يحمي من replay بعد المسح.

**دعوات:** رابط دائم هو الخيار الافتراضي، ويمكن 7d/24h/1h/one-use؛ minimum account age 3 days لمكافأة الدعوة؛ milestones 5/15/30 مع XP 300/900/2000. Themes والتعويض لكل فئة محفوظة في `INVITE_TIERS`؛ جميع قيم/رسائل tiers تظل من مصدرها وتظهر في feature matrix. تتبع invite cache/members، joins الحقيقية/المغادرة/fake، ومكافأة idempotent.

### 4.7 المتجر والهدايا والتذاكر

- متجر خدمات أعضاء، حد 3 خدمات لكل بائع، حد مستوى 5 لعرض الخدمة، حد صفقتين مفتوحتين لكل مشترٍ، كل صفقة في ticket خاصة؛ احتيال/نزاع له مسار إشراف، والتقييم يُسمح به بعد صفقة مكتملة موثقة.
- حذف/إيقاف خدمة يحترم open deal وattempt ledgers؛ فشل إرسال بطاقة الخدمة أو فتح ticket لا يكرر العملية تلقائيًا.
- التذاكر المعروفة: دعم، تقديم صانع محتوى، تقديم أميرات/رتبة، صفقة متجر، استئناف؛ أنواع `support/streamer/princess/deal/appeal` وسجل lifecycle والتقييمات عند تفعيل flag.
- عناصر التذكرة: المالك، النوع، الحالة، القناة/الرسالة، transcript/archive، مراجعة قبول/رفض، من أغلق/أعاد الفتح، rating request، snapshot للأطراف.
- `TICKET_FEEDBACK_ENABLED=0` افتراضيًا؛ الطلبات الخاصة بعد الإغلاق لا ترسل ما لم تُفعّل بعد مراجعة.
- لا تعرض اللوحة transcript أو محتوى تذكرة إلا لموظف مفوض وبحسب أقل صلاحية؛ سجل من فتح/صدّر أي محتوى حساس.

### 4.8 صناع المحتوى والبث

- المنصات الحالية: YouTube, Twitch, Kick, TikTok, Facebook؛ Monitor loop tick 60s، intervals: YouTube 60s، Twitch/Kick 90s، TikTok 180s، Facebook 300s؛ بعد 5 فشلات cooldown 600s.
- stream live announcement cooldown لكل منصة 4 ساعات؛ قوالب platform/ember/ocean/royal/emerald؛ max 3 خدمات seller ينطبق في المتجر وليس على creators.
- لكل creator يمكن قنوات مستقلة/روابط لكل منصة، قناة فيديو YouTube مستقلة بحسب التسجيل؛ أقسام كل creator منفصلة، و`CAT_STREAMS` موضع ترتيب لا فئة عامة يجب إنشاؤها.
- OAuth أو روابط المنصات لا تعتبر موثوقة بمجرد الإدخال؛ validate/allowlist قبل الحفظ. سجل effect intent يسبق أي نقل/أرشفة/تغيير صلاحيات. `STREAMER_AUTO_ARCHIVE_ENABLED=0`.
- القديمة الخاصة بقنوات المنصات معروفة للتوافق/archive لكنها ليست وجهة النشر الحالية (`STREAM_PLATFORM_CHANNELS=[]`).

### 4.9 المحتوى والأخبار والألعاب

- مصادر: GamerPower giveaway discovery، Epic free games، Steam free games، GOG free games، Steam news للألعاب CS2 / PUBG Battlegrounds / Apex Legends / Overwatch 2 / Call of Duty / GTA V.
- التفضيلات لكل guild ومجموعة الألعاب في DB؛ `content_settings` تحفظ وجهة ثم تفعيل المصدر منفصل، `/content_preview`, `/news_preview`, `/content_audit` لا تنشر.
- GamerPower polling 15 دقيقة، بحد 3 منشورات في الدورة؛ النشر عبر outbox/dedup عند تفعيل `CONTENT_AUTOPUBLISH_ENABLED=0`.
- notifications للأعضاء اختيارية باشتراك صريح، `MEMBER_CONTENT_NOTIFICATIONS_ENABLED=0`، قنوات DM ومعدل لكل مستخدم/guild.
- شبكة المصادر تتطلب HTTPS، hosts allowlisted، منع redirect، DNS public-address validation، حجم response 512KiB، مهلة 15s، connector concurrency محدود، storefront URL allowlist، ولا اتصال حي بالمصادر في CI.
- مصدر الاكتشاف ليس مصدر نشر متجر دون تحقق رابط رسمي. لا تفعيل outbox أو الناشر القديم تلقائيًا.

### 4.10 اللوحات والصور واللغة العربية

- تصميم ثابت عبر `panel_style.py`; rendering للصور العربية في `panel_image.py`; bidi في `bidi_utils.py`; خط/ترخيص محليان؛ شعار `cb_logo.png` مطلوب؛ دعم full-content panels/RTL/نصوص وأزرار وقوائم، مع fingerprints وupsert/recovery.
- ملفّات الأصول الحالية تشمل `cb_logo.png`, `welcome_card_bg.png`، وGIFs مخصصة لـ`gaming`, `intro`, `invites`, `roles`, `rules`, `shop`, `streams`, `suggestions`, `tickets`, `verify`, `warning`, `welcome`، إضافة إلى fonts. يُجرد كل asset بالمسار والحجم والترخيص والاستخدام/الـpanel key قبل النقل؛ لا استبدال للشعار ولا حذف للرموز التسعة.
- مفاتيح ثابتة للـpanels وcustom IDs والرسائل في `cogs/panels.py`, `panel_publish_store.py`، واختبارات اللوحات والأرشيف والمصالحة.
- إعداد الواجهة يعرض preview للصورة والرسالة الحقيقية قبل النشر. تعديل نص/لون/أصل صورة لا يتجاوز حجم Discord أو قيد 256MB في الاستضافة. الكاش محدود ولا يكتب أصولًا ضخمة على قرص deployment.
- لا حذف رسالة/لوحة عند خطأ scan budget؛ recovery ينفذ اعتمادًا يدويًا بعد مطابقة candidate، fingerprint والـreference المتوقعة.

### 4.11 المجتمع والتفاعل والمحتوى الذي يرسله الأعضاء

- القنوات العامة تحت `PUBLIC_CHAT_LOCKDOWN=True`: القراءة للأعضاء والكتابة المقيدة حسب policy؛ التعريف والاقتراحات تظل بتفاعلات/modals من البوت؛ الكتابة الحرة تكون في الغرف المؤقتة والمساحات الخاصة المعتمدة.
- فلتر الميديا يقيّد domains/extensions؛ لا يحوّل النصوص المرسلة من مصادر خارجية إلى mention/Markdown قابل للتنفيذ.
- sticky guide messages تتحدث diff حسب fingerprint؛ التنظيف القديم للنسخ المكررة معطل افتراضيًا.
- suggestion lifecycle: اقتراح modal، نشر بطاقة وتصويت، status ومسار مراجعة؛ حفظ message/thread IDs وليس البحث بالاسم.

---

## 5. هيكل السيرفر المخطط في الكود (26 موردًا ثابتًا)

### 5.1 الفئات / أماكن ترتيبها

القيم الأسماء الحالية defaults قابلة للتخصيص. `📺 ┇ صنّاع المحتوى` هو موضع ترتيب للأقسام المنفصلة لا parent category عام.

| الترتيب | الفئة/الموضع | القنوات المخططة | ملاحظة |
|---:|---|---|--- |
| 1 | `🚪 ┇ البوابة` | القوانين، التحقق، الترحيب، الرتب، لا-تكتب | بوابة الدخول؛ لا تفتح بقية السيرفر لغير الموثق |
| 2 | `📣 ┇ الأخبار والإنجازات` | الإعلانات، المستويات | نشر رسمي/قراءة فقط بحسب الدور |
| 3 | `📺 ┇ صنّاع المحتوى` | ترتيب أقسام creators المنفصلة | اسم ترتيب legacy/marker، لا تنشئ parent تلقائيًا |
| 4 | `💬 ┇ العام` | دردشة عامة، أوامر، دعوات، تعارف، وسائط، اقتراحات، الأعضاء | `الأعضاء` voice counter حسب plan |
| 5 | `🌐 ┇ المجتمع` | مدخل غرف الألعاب، مدخل الغرف الترفيهية | الديناميكي ينشأ عند الطلب؛ لا يخلق أقسامًا عشوائية |
| 6 | `🎮 ┇ الألعاب` | شات الألعاب، أخبار الألعاب، الألعاب المجانية | قنوات نصية ثابتة |
| 7 | `🛒 ┇ السوق والدعم` | تذاكر الدعم، المتجر | قنوات ثابتة مع tickets خاصة |
| 8 | `🔐 ┇ إدارة الطاقم` | شات الطاقم، إدارة الرومات، سجل العقوبات، سجل السيرفر | خاصة بالموظفين/الـbot |
| 9 | `🔇 ┇ الغياب` | الغياب | AFK voice؛ آخر قسم حسب الخطة |

توزيع القنوات: Gateway 5، News 2، General 7، Community 2، Gaming 3، Shop 2، Ops 4، AFK 1 = **26**. اثنان من القائمة (الأعضاء، الغياب) voice وفق `PLAN_VOICE_CHANNELS`; بقية القنوات نصية. الحالة الحية يجب أن تتحقق من type/IDs قبل أي تطبيق.

### 5.2 سجل القنوات الثابتة ومواصفاتها الحالية

السلو مود بالثواني. Topics أدناه هي النصوص الافتراضية من `CHANNEL_SPECS` بعد التنسيق المعتاد؛ `👥・الأعضاء` عدّاد يُلتقط Topic الفعلي له من Discord. لا يعاد صياغة أي نص أثناء النقل دون موافقة.

| الفئة | الاسم الافتراضي | النوع | Slowmode | الغرض/Topic الحالي |
|---|---|---|---:|--- |
| Gateway | `📜・القوانين` | نصي | 0 | 📜 قوانين السيرفر بالعربي والإنجليزي — اقرؤها قبل أي شيء ثم اضغط زر الإقرار. |
| Gateway | `✅・التحقق` | نصي | 0 | ✅ اضغط زر التفعيل واكتب كود التحقق الظاهر في الصورة. |
| Gateway | `🎉・الترحيب` | نصي | 0 | 🎉 أهلاً بالأعضاء الجدد — بطاقة الترحيب تظهر هنا لكل عضو جديد. |
| Gateway | `🎭・الرتب` | نصي | 0 | 🎭 اختر جنسيتك، ألعابك، إشعاراتك، أو صانع المحتوى المفضل من القوائم أدناه. |
| Gateway | `🚨・لا-تكتب` | نصي | 0 | 🚨 قناة تنبيه أمني: لا تكتب هنا. الرسالة تُحذف ويُطبّق كتم تلقائي لمدة 7 أيام. إذا دخلت بالخطأ، غادر القناة. |
| News | `📢・الإعلانات` | نصي | 0 | 📢 أخبار وإعلانات السيرفر الرسمية — للقراءة فقط. |
| News | `⭐・المستويات` | نصي | 0 | ⭐ روم الترقيات والإنجازات — للقراءة فقط • الرتب التلقائية عند المستويات 5 و10 و18 و30. |
| General | `💬・الدردشة-العامة` | نصي | 3 | 💬 ساحة العرض العامة — القراءة للجميع والكتابة للإدارة والبوت؛ الدردشة داخل الغرف المؤقتة. |
| General | `⌨️・الأوامر` | نصي | 3 | ⌨️ روم أوامر البوت للأعضاء فقط (/profile /invites /daily /quests /leaderboard /cosmetics /when /help) — الرسائل النصية العادية تُحذف تلقائيًا. |
| General | `🎟️・الدعوات` | نصي | 0 | 🎟️ بوابة الدعوات الشخصية — استخرج رابطك الدائم وبطاقة دعوتك المصممة حسب رتبتك وتابع عدد من دعوتهم تلقائيًا. |
| General | `👋・التعارف` | نصي | 10 | 👋 عرّف نفسك (+50 XP لأول تعريف!) — اضغط زر التعريف لفتح النموذج والبوت ينشر بطاقتك. |
| General | `🖼️・الوسائط` | نصي | 5 | 🖼️ معرض الميديا — العرض للجميع والرفع للإدارة؛ شارك لقطاتك داخل الغرف المؤقتة. |
| General | `💡・الاقتراحات` | نصي | 10 | 💡 اضغط زر «قدّم اقتراحًا» أسفل الروم — يتحول تلقائيًا لكارت تصويت. |
| General | `👥・الأعضاء` | صوتي/عداد | 0 | عداد عدد الأعضاء؛ المعرّف والقيمة الحية يُلتقطان من Discord. |
| Community | `🎮・غرف-الألعاب` | نصي | 0 | 🎮 اختر لعبتك وحجم الفريق والاسم (اللعبة أو المالك). كل فريق له قناة صوت منفصلة بحد أعضاء واضح. |
| Community | `🏠・غرف-التجمع` | نصي | 0 | 🏠 رومات ترفيهية عند الطلب: دردشة وسينما وأجواء هادئة — الروم بتتولد بالضغطة وبتتقفل تلقائيًا. |
| Gaming | `💬・شات-الألعاب` | نصي | 3 | 💬 شات الألعاب العام — كل الألعاب في مكان واحد. |
| Gaming | `📰・أخبار-الألعاب` | نصي | 0 | 📰 قناة ثابتة لأخبار الألعاب والتحديثات — للقراءة فقط. |
| Gaming | `🎁・الألعاب-المجانية` | نصي | 0 | 🎁 عروض ألعاب مجانية جديدة مع صور وروابط المطالبة — للقراءة فقط. |
| Shop | `🎫・تذاكر-الدعم` | نصي | 0 | 🎫 افتح تذكرة دعم أو تقديم ستريمر/بنات أو تذكرة صفقة متجر. |
| Shop | `🛒・المتجر` | نصي | 0 | 🛒 حماية المتجر المزدوجة: العرض للفل 5+ فقط والصفقات داخل تذكرة صفقة — النصب = حظر. |
| Ops | `🔐・شات-الطاقم` | نصي | 0 | 🔐 غرفة العمليات وشات الإدارة — دليل الأوامر الإدارية ومصفوفة الحماية مثبّتان هنا. |
| Ops | `🛠️・إدارة-الرومات` | نصي | 0 | 🛠️ لوحة الإدارة: إنشاء أو تعديل أو حذف أي روم وتنسيق محتواها تلقائيًا. |
| Ops | `🔨・سجل-العقوبات` | نصي | 0 | 🔨 كل عقوبة تتسجل هنا. |
| Ops | `👁️・سجل-السيرفر` | نصي | 0 | 👁️ دخول وخروج وتعديل وحذف الرسايل. |
| AFK | `🔇・الغياب` | صوتي | 0 | 🔇 غرفة الغائبين مؤقتًا — يتحول هنا تلقائيًا بعد 15 دقيقة سكون. |

### 5.3 Specs إضافية لموارد ديناميكية

هذه ليست ضمن الـ26 الثابتة؛ لا تنشأ جميعها دائمًا:

| المورد | الاسم الافتراضي | slowmode | لماذا ديناميكي |
|---|---|---:|--- |
| شات كل لعبة | `💬・شات-اللعبة` | 3 | لا تنشأ الأقسام المنفصلة افتراضيًا (`GAME_SECTIONS_SEPARATE=False`) |
| clips لعبة | `🎬・لقطات-اللعبة` | 5 | legacy/alias؛ media hub الحالية مدمجة |
| Creator live | `🔴・البث` | 0 | لكل creator/platform عند الربط |
| Creator videos | `🎬・الفيديوهات` | 0 | قناة YouTube مستقلّة عند التسجيل |
| Creator fans | `💬・شات-المعجبين` | 5 | لكل creator مع overwrite خاص |
| Creator ideas | `📋・أفكار-المحتوى` | 10 | لكل creator/feature config |

### 5.4 الأسماء القديمة وإعادة التسمية

- خرائط `LEGACY_CATEGORY_RENAMES`, `LEGACY_CHANNEL_RENAMES`, `LEGACY_ROLE_RENAMES`, `LEGACY_VOICE_RENAMES` مصدر توافق فقط.
- عند وجود مورد legacy والهدف غير موجود، النظام الحالي قد يعيد تسمية الموجود للمحافظة على ID وسجل الرسائل. عند وجود الاثنين، تُمنع المزاوجة الآلية ويجب reconciliation.
- القائمة الكاملة للـaliases تبقى في `config.py` وتُستخرج آليًا إلى `feature-matrix`; لا نسخها إلى جدول ثانٍ يدويًا.
- شاشة الاسم تعرض alias/history، rename target conflict، source ID وexpected revision قبل التغيير.

---

## 6. جرد الرتب والقوائم الحالية

### 6.1 أدوار الإدارة — الاسم/المستوى/اللون/الصلاحيات

| المستوى | الرتبة الافتراضية | اللون | Hoist | صلاحيات Discord في تعريف الدور | ملاحظات |
|---:|---|---|---|---|--- |
| 5 | `👑 ┇ المؤسس` | `#F1C40F` | نعم | Administrator | مالك/مؤسس موثوق عبر `OWNER_IDS` أيضًا |
| 4 | `⚜️ ┇ نائب المؤسس` | `#E67E22` | نعم | manage_messages/threads/nicknames, kick/ban/moderate, audit log, voice move/mute/deafen, events | ليس Administrator ولا manage roles/channels/guild/webhooks/everyone |
| 4 | `🛡️ ┇ رئيس الإدارة` | `#E74C3C` | نعم | مشابه للنائب ضمن list code | عمليات حساسة تخضع لـ `need_level` |
| 3 | `⚔️ ┇ مشرف` | `#3498DB` | نعم | messages/threads, kick, moderate, audit, nicknames, voice controls | لا ban/roles/channels/guild |
| 2 | `🎧 ┇ الدعم الفني` | `#9B59B6` | نعم | moderate, nicknames, voice controls | دعم وتذاكر دون kick/ban/clear bulk |

ترتيب hierarchy في `ROLE_HIERARCHY`: المؤسس، رتبة النظام مخفية، نائب/رئيس/مشرف/دعم، الأدوار الخاصة، سلّم Legend→Brother→Veteran→Active→Gamer→Verified، Bots/International، alerts، Mover. ترتيبات Discord الحية لا تفترض مطابقتها؛ تُسجل في snapshot.

### 6.2 الأدوار الخاصة/المستويات/الإشعارات

| المفتاح/الغرض | الاسم الافتراضي | اللون | Hoist/سياسة |
|---|---|---|--- |
| bot | `⚙️ ┇ نظام الكلان` | `#FF8C2A` | مخفي، تحت المؤسس هرميًا |
| clan | `🔥 ┇ أخوة الكلان` | `#C0392B` | ظاهر؛ يدوي بعد مراجعة |
| vip | `💎 ┇ نخبة السيرفر` | `#00D1FF` | ظاهر؛ يدوي |
| creator | `🎥 ┇ صانع محتوى` | `#9146FF` | ظاهر؛ معتمد |
| ladies | `🌸 ┇ أميرات الكلان` | `#FF69B4` | ظاهر؛ عبر التذاكر ومراجعة |
| legend | `🌟 ┇ أسطورة الكلان` | `#FFD700` | ظاهر؛ تلقائي بالتقدم |
| brother | `🦁 ┇ من الإخوة` | `#E74C3C` | ظاهر؛ تلقائي بالتقدم |
| veteran | `🎯 ┇ محترف` | `#F97316` | ظاهر؛ تلقائي بالتقدم |
| active | `⚡ ┇ متفاعل` | `#2ECC71` | ظاهر؛ تلقائي بالتقدم |
| gamer | `🎮 ┇ لاعب` | `#5865F2` | ظاهر؛ رتبة بداية |
| verified | `✅ ┇ عضو موثّق` | `#2ECC71` | مخفي؛ protected ID |
| bots | `🤖 ┇ البوتات` | `#00D4FF` | مخفي |
| international | `🌍 ┇ عالمي` | auto | غير ظاهر افتراضيًا |
| news | `📢 ┇ إشعارات الأخبار` | `#1ABC9C` | mentionable false افتراضيًا |
| ping | `🔔 ┇ تنبيهات عامة` | `#F1C40F` | mentionable false افتراضيًا |
| mover | `🚚 ┇ ناقل الأعضاء` | `#16A085` | صفر permissions؛ النقل عبر أوامر مسجلة |

### 6.3 رتب البلدان والألعاب

- البلدان العربية (22): مصر، السعودية، الإمارات، الكويت، قطر، البحرين، عُمان، اليمن، العراق، سوريا، لبنان، الأردن، فلسطين، ليبيا، تونس، الجزائر، المغرب، موريتانيا، السودان، الصومال، جيبوتي، جزر القمر.
- بلدان أخرى (24): أمريكا، بريطانيا، فرنسا، ألمانيا، إسبانيا، إيطاليا، هولندا، السويد، كوريا الجنوبية، الصين، تركيا، إيران، باكستان، الهند، بنغلاديش، إندونيسيا، ماليزيا، روسيا، أوكرانيا، البرازيل، كندا، أستراليا، اليابان، المكسيك.
- ألعاب أدوار (10): Valorant، PUBG Mobile، Call of Duty، GTA V، EA Sports FC، Fortnite، Free Fire، Minecraft، Rocket League، League of Legends.
- اللون، permissions, mentionability, managed/hoist position لكل role حي تُلتقط من Discord؛ أسماء الدول/الألعاب الحالية source data ثابتة ويجب أن تصبح قابلة للتعديل مع validation/IDs وأثر معروف.

---

## 7. الأوامر والتفاعلات التي يجب أن تبقى في الجرد

الـslash registry التالية مستخرجة من decorators الحالية؛ يكتمل inventory آليًا بباقي context-menu commands والأزرار والقوائم والمودالات/custom IDs والevents قبل تنفيذ النقل.

| المجال | الأوامر الحالية (أسماء slash) |
|---|--- |
| عام/عضو | `about`, `help`, `profile`, `leaderboard`, `daily`, `quests`, `cosmetics`, `gift`, `receipts`, `salute`, `squad`, `when`, `whenis`, `invites`, `creators`, `creator` |
| إعداد/مؤسس | `setup`, `update`, `control`, `db_backup`, `wipe`, `health`, `text_catalog`, `operations_summary`, `announce`, `mvp` |
| إدارة الأدوار والصنّاع | `giverank`, `takerank`, `streamer-admin add`, `streamer-admin remove`, `streamer_audit`, `testwelcome` |
| الإشراف | `fixperms`, `raidmode`, `warn`, `warnings`, `clearwarn`, `mute`, `unmute`, `kick`, `ban`, `clear`, `lock`, `unlock`, `slowmode` |
| اللوحات | `panel_audit`, `panel_recover`, `panel_publish` |
| الغرف | `gameroom`, `managerooms`, `game_room_audit`, `game_room_intents`, `game_room_prepare`, `game_room_recover`, `room_release`, `move`, `move_all`, `lfg_interest` |
| المحتوى | `content_settings`, `content_game`, `content_games`, `content_interest`, `content_preview`, `news_preview`, `content_audit` |

**تفاعلات غير slash يجب إدخالها بالمصفوفة:** verification CAPTCHA/persistent views، role selectors، welcome greet، suggestions vote/modal، ticket open/close/claim/rating/approval, shop service/deal/vouch, smart room/game room controls, creator controls, sticky panels, report/save-message context menus، wildcard/spy/clip games، buttons/selects/modals، واللوحات ذات `custom_id` الدائم.

لكل command/interaction يسجل: name/custom_id/version, caller scope, role-level + default Discord permissions, guild/DM, intents, inputs/validation, response visibility/defer, side effects, tables, rate limits/idempotency, stale behavior, tests.

---

## 8. إعدادات البيئة والقيم القابلة للتحكم

لا تُعرض قيم IDs أو الأسرار الحقيقية في الخطة/لوحة الويب. هذه قائمة مفاتيح الكود ومصدر الحقيقة، والقيمة الفعلية تقرأ من secret store الخاص بالاستضافة عند مرحلة التشغيل فقط.

| المفتاح | التصنيف | الوضع الافتراضي/المعنى |
|---|---|--- |
| `DISCORD_TOKEN` / `BOT_TOKEN` | Secret/startup | واحد مطلوب؛ `DISCORD_TOKEN` له الأولوية |
| `OWNER_IDS` | Secret-like identity/startup | مطلوب، قائمة IDs للمؤسسين الموثقين |
| `PRIMARY_GUILD_ID` | Startup identity | مطلوب مع strict lock |
| `GUILD_ID` | Startup identity | اختياري، يطابق primary أو يرفض التعارض |
| `ALLOWED_GUILD_IDS` | Startup identity | allowlist إضافية |
| `STRICT_GUILD_LOCK` | Security/startup | افتراضي 1، يقفل على guild المسموح |
| `BOT_TIMEZONE` | Runtime/startup | `Africa/Cairo` |
| `DB_FILE` | Storage/startup | `clan_brothers.db` |
| `CB_SINGLE_PROCESS` | Host/startup | 0؛ host/supervisor mode يحدد الاستخدام |
| `LOG_FILE` | Ops/startup | `.runtime/bot.log` |
| `LOG_MAX_BYTES` | Ops/startup | 2 MiB default, allowed 2–5 MiB |
| `AUTO_MIGRATIONS_ENABLED` | Schema/security | 0؛ أي تفعيل يحتاج review/backup |
| `PHASE_SCHEMA_BOOTSTRAP` | Schema/startup | 1؛ المخطط الكامل للتركيب الجديد |
| `CONTENT_AUTOPUBLISH_ENABLED` | Feature flag | 0 |
| `MEMBER_CONTENT_NOTIFICATIONS_ENABLED` | Feature flag/privacy | 0 |
| `TICKET_FEEDBACK_ENABLED` | Feature flag | 0 |
| `OPERATIONS_DAILY_SUMMARY_ENABLED` | Feature flag | 0 |
| `OPERATIONS_DAILY_SUMMARY_HOUR` | Schedule | 9، نطاق 0–23 بتوقيت البوت |
| `GAME_ROOM_RESERVATIONS_ENABLED` | Critical feature flag | 0 |
| `GAME_ROOM_CLEANUP_ENABLED` | Destructive feature flag | 0 |
| `GAME_ROOM_CLEANUP_GRACE_SECONDS` | Room setting | 300، حدود 60–86400 للflag path |
| `AUTO_ROOM_CLEANUP_ENABLED` | Destructive feature flag | 0 |
| `GAME_ROOM_BACKFILL_ENABLED` | Data migration flag | 0، يحتاج staging/review |
| `LFG_NOTIFICATIONS_ENABLED` | Privacy/feature flag | 0؛ رسائل خاصة لمن اشترك فقط |
| `STREAMER_AUTO_ARCHIVE_ENABLED` | Destructive feature flag | 0 |
| `LEGACY_CHANNEL_CLEANUP_ENABLED` | Destructive feature flag | 0 |
| `LEGACY_MESSAGE_CLEANUP_ENABLED` | Destructive feature flag | 0 |
| `LEGACY_STICKY_CLEANUP_ENABLED` | Destructive feature flag | 0 |
| `LEGACY_FREE_GAME_PUBLISH_ENABLED` | Legacy publishing flag | 0 |
| `PURGE_EXPIRED_ENABLED` | Data retention flag | 0 |
| `TWITCH_GQL_CLIENT_ID` | External integration config | فارغ ما لم يضبطه المالك |
| `MENTIONABLE_ROLES` | Security | فارغ افتراضيًا، أي الأدوار غير mentionable |

**تصنيف الإعدادات في الواجهة:**

- `read_only_secret`: يُعرض وجوده/صحته فقط، لا القيمة.
- `restart_required`: لا يعدّل أثناء التشغيل؛ يعرض القيمة الحالية والتعليمات وإعادة التشغيل المتوقعة.
- `runtime_safe`: قيمة DB محددة مع range/validation وpreview.
- `security_critical`: founder-only، step-up confirmation، audit وسبب إلزامي.
- `destructive_flag`: مغلق افتراضيًا، لا toggle من Admin عام، يتطلب schema/preflight/recovery evidence.
- `retired`: مخفي من التحكم ولا يُعاد تفعيله؛ يبقى موثقًا للتوافق عند الحاجة.

يمنع أن تكتب لوحة الويب `.env` أو تغيّر موارد host عبر API؛ إعداد deployment والـsecret store يظل خارج لوحة Discord/app.

---

## 9. بيانات SQLite والترحيلات

- نفس ملف DB والمخطط الحالي في أول إعادة تصميم؛ لا إعادة تسمية tables ولا تغيير engine بالتزامن مع features.
- `db/schema.py` ينشئ base schema؛ `migrations/phase*.sql` تضيف وتطور وظائف مرحلية؛ توجد phases 1–9 و11–16 و18–21 (19 ملفات؛ غياب phase10/17 لا يعني إنشاءهما دون سبب).
- مجموعات الجداول (الاسم الكامل الفعلي محفوظ في `db/schema.py` وmigrations):
  - config/ops: `guild_cfg`, `applied_updates`, `schema_migrations`, `trusted_staff_roles`, `protected_role_ids`, `admin_reconciliation_audit`, `admin_daily_summary_receipts`.
  - member/verification/moderation: `warnings`, `profanity_strikes`, `verification_events`, `anti_nuke_events`, `member_history`, `welcome_greets`, `intro_done`.
  - XP/economy: `xp`, `xp_month`, `xp_week`, `daily_streak`, `xp_wipe_epochs`, `cosmetic_purchase_receipts`, `gift_transfers`, `mvp_period_runs`.
  - invitations/community: `invite_cache`, `invite_stats`, `personal_invites`, `invite_members`, `suggestions`, `vouches`.
  - rooms: `temp_voices`, `smart_rooms`, `game_rooms`, `game_room_presets`, `room_instance_intents`, `game_room_reservations`, `game_room_owner_reservations`, `game_room_creation_guards`, `game_room_recovery_audit`, `game_room_cleanup_attempts`, `lfg_interests`, `lfg_notification_receipts`, `temp_voice_delete_intents`.
  - shop/tickets: `services`, `shop_deals`, `shop_service_controls`, `shop_service_attempts`, `ticket_lifecycle`, `ticket_rating_requests`, `streamer_applications`.
  - content/panels: `free_game_posts`, `free_game_sync_state`, `content_outbox`, `guild_content_settings`, `guild_content_game_preferences`, `guild_dynamic_news_games`, `member_content_subscriptions`, `member_content_notification_receipts`, `panel_publish_attempts`.
  - streamer: `streamers`, `streamer_channels`, `streamer_platform_state`, `streamer_effect_intents`, `legacy_effect_intents`.
- `game_room_reservations_multi` و`shop_service_attempts_rebuild` جداول مرحلية مؤقتة داخل migrations لإعادة البناء/إعادة التسمية، وليستا جداول دائمة مطلوبة في runtime بعد اكتمال migration.
- التحقق الآلي يستخرج القائمة والحقول/indices/triggers من live schema وmigrations، ويطابق caller functions والكتابة والقراءة.
- SQLite settings الحالية: WAL، synchronous NORMAL، busy_timeout 15000ms، foreign_keys ON، temp_store MEMORY، cache_size -2000 pages. توجد قفلة DB shared 30s وwarning بعد 5s؛ عمليات الكتابة الثقيلة يجب أن تبقى خارج event loop.
- اختبارات مطلوبة: DB جديدة وقديمة؛ migrations ordering; backup API snapshot; integrity_check/foreign_key_check; cross-language read/write parity؛ إيقاف/crash بعد intent وقبل/بعد Discord effect؛ لا ملف إنتاج مشترك بين نسختين.
- إعداد النسخ: قرار المشروع يمنع نسخ DB دائم على قرص التطبيق؛ `/db_backup` snapshot مؤقت باستخدام SQLite backup API يرسل خاصًا للمالك ثم يمسح. مزود الاستضافة يعرض backup واحدًا في لقطة الحساب؛ اختبار الاستعادة منفصل عن التنفيذ.

---

## 10. الصلاحيات والهوية والأمان

### 10.1 نموذج لوحة الويب

- **Founder:** مطابق لـ`OWNER_IDS` المؤكدة؛ كل modules بما فيها منح التفويض، سياسات الأمن، والتغييرات الحساسة.
- **Admin:** صلاحيات مفوضة لكل module/action؛ لا تكفي تسمية Discord role. يحدد التفويض المخزن IDs للـroles/users ويُراجع live قبل كل تنفيذ.
- **Staff scoped:** يمكنه رؤية تذاكر أو moderation أو غرف فقط بحسب policy، من دون ضبط إعدادات عامة.
- **Member:** لا وصول لأي route إداري. واجهات العضو داخل Discord تبقى بحسب current behavior.
- هوية الـOAuth لا تمنح نفسها صلاحية مؤسس؛ ربط Discord user ID من callback مع allowlist ويعاد تحقق العضوية/الدور عند الإجراء.
- حماية OAuth: exact redirect URI، state عشوائي مرتبط بجلسة، token exchange بالخلفية، client secret خارج الواجهة، session rotation، logout/revoke، rate limit، حماية CSRF.

### 10.2 Discord intents والـbot permissions

`bot.py` يفعّل حاليًا intents: `guilds`, `members`, `presences`, `message_content`, `voice_states`, `reactions`, `moderation` من `Intents.default()`. يجب إنتاج جدول feature→event/fields→intent→portal privileged status. لا تقليل أو إضافة قبل أثبات الاستخدام.

- صلاحية Administrator حاليًا على الدور الرسمي/المؤسس حسب setup، لكن خطة إعادة التصميم لا توسعها؛ مراجعة فعلية على app permissions/bot role position قبل تغيير.
- `@everyone` حد أدنى حاليًا: `read_message_history`, `use_application_commands`; القوانين والتحقق هما بوابتا الزوار المفتوحتان عبر overwrite حسب setup.
- default role mentionable false؛ `MENTIONABLE_ROLES` فارغ default.
- الأدوار المحمية تحل بالـID من registry، لا بالاسم وحده.
- لا exposing audit logs أو transcripts أو member history عبر API العام.

---

## 11. نموذج التحكم بالأسماء والموارد

كل نوع مورد يحتوي سجلًا منطقيًا مستقلًا عن الاسم:

```text
ResourceIdentity {
  guild_id, discord_id, resource_type,
  logical_key, current_display_name, desired_display_name,
  parent_id, position, topic, slowmode,
  permission_snapshot_hash, source_revision,
  status, last_seen_at, last_applied_at
}
```

### قواعد التعديل

1. اختيار resource من snapshot موثوق؛ الاسم للعرض فقط، والـID للتنفيذ.
2. إدخال اسم ضمن حدود Discord/Unicode، فحص collisions داخل النوع/الفئة، normalization، emoji/Arabic BiDi preview.
3. معاينة old→new وحالة المورد والتأثير، وفحص صلاحيات البوت/role hierarchy.
4. تأكيد من صاحب الصلاحية، مع expiry للمعاينة وexpected revision لمنع stale apply.
5. تنفيذ rename فقط؛ لا تغيير permissions أو parent أو delete إلا عبر عملية مستقلة.
6. حفظ audit قبل/بعد والـDiscord response؛ عند timeout حالة العملية `unknown` تحتاج reconcile ولا تعاد blindly.
7. rollback للـname السابق فقط إذا المورد ما زال بنفس ID والحالة الحالية تطابق revision؛ لا فرض استرجاع فوق تغيير خارجي أحدث.

### إعدادات اسم قابلة للتخصيص

- أسماء الفئات والقنوات الثابتة من §5 تحفظ كـdefaults الحالية.
- قوالب dynamic game room: emoji + game slug + mode + owner/custom alias، مع حد أقصى وطول آمن.
- قوالب creator channels: اسم creator/platform/kind، مع منع تكرار وفصل القسم.
- اسم/Topic/slowmode لكل channel؛ name/color/hoist/mentionable لكل role. صلاحيات role وchannel overwrites ليست ضمن محرر الأسماء وتحتاج شاشة أمن منفصلة.
- لا تغيير legacy aliases أو ظهور كلمة عربية/إنجليزية أو الرسائل المرئية تلقائيًا؛ custom label لا يعيد كتابة محتوى أعضاء قديم.

---

## 12. لوحة التحكم: خريطة الشاشات

| الشاشة | البيانات والإجراءات | حد الوصول/الحماية |
|---|---|--- |
| Overview | حالة البوت، Gateway، DB, jobs, feature flags, pending intents, warnings | ملخص؛ IDs/PII محدودة |
| Server map | فئات/قنوات/غرف/roles/IDs/ترتيب/topic/slowmode | رؤية scoped؛ snapshot freshness |
| Names & templates | إعادة تسمية/قوالب، معاينة Arabic/RTL، collision check | rename-only Admin مفوض؛ Founder للتغييرات الكثيرة |
| Roles | أسماء/ألوان/ترتيب/hoist/mentionable/مستخدمي الدور | permission edits Founder-only مع diff |
| Permissions | effective overwrites وbot capability / role hierarchy | read-only أولًا؛ أي apply step-up/2FA if available |
| Onboarding | rules, verify panel, CAPTCHA settings, welcome theme/channel, role mapping | تغييرات حساسة founder/admin المفوض |
| Moderation | warning counts, active raid/lockdown, filters state, logs | أسباب حساسة masked؛ delete/ban منفصل |
| Rooms | active/suspected/stale rooms, owner, limits, cleanup intents, recovery | لا delete إذا unknown presence؛ confirm + proof empty |
| XP & economy | XP policy/roles/daily/quests/gifts/cosmetics/receipts | لا تعديل أرصدة مباشرة؛ correction ledger فقط |
| Invites & community | invite attribution/stats, sessions, suggestions, salute, opt-ins | member privacy؛ aggregates افتراضيًا |
| Shop & tickets | services, open deals, lifecycle, review, ratings, transcript access | RBAC per action; sensitive audit |
| Creators & content | creator registry/platform state/source settings/outbox/notifications | نشر معطل افتراضيًا; validate URLs |
| Panels & design | image previews, text catalog, logos, fingerprint/recovery | لا حذف/recovery تلقائي |
| Operations | current config, schema, backups, migrations, restart-required changes | database destructive actions founder-only |
| Audit log | actor/action/target/old/new/status/reason/correlation | immutable append; export sanitized |

---

## 13. الأوامر والعمليات الحالية التي تتحول لأزرار أو تبقى

| العملية | مكانها المقترح بالويب | ملاحظة التوافق |
|---|---|--- |
| `/setup` | Server map → Preview setup | لا ينفذ دون preview ثم confirmation |
| `/update` | Operations → Reconciliation | scopes/status الحالية تبقى: status, review_all, preview_panels, preview_structure, preview_gateway, preview_schema, preview_mvp, panels_diff, perms, full_repair؛ غير preview خطر |
| `/control` | Overview → feature controls | إبقاء 6 فئات control الحالية وhealth/schema safety gates |
| `/managerooms` | Rooms / Server map | الويب ليس سببًا لإزالة command؛ parity أولًا |
| `/gameroom` | Member bot UI؛ لوحة الويب تعرض status فقط | تحكم المالك داخل Discord محفوظ |
| `/fixperms` | Server map → permission diff | لا rename حسب الوصف الحالي |
| `/db_backup` | Operations → backup request | نفس السياسة: مؤقت، private founder، zero persistent disk |
| `/wipe` | Operations → danger zone | Founder-only, existing confirmation, disabled from dashboard until multi-step challenge/recovery plan |
| `/health` | Overview | كل الصحة الفنية متاحة دون تفاصيل أسرار |
| `/panel_audit/recover/publish` | Panels | audit/preview first، لا auto-delete |
| `/game_room_audit/intents/prepare/recover/release` | Rooms → intents | Read-only by default; explicit repair action |

تبقى slash commands مدعومة حتى بعد إضافة الويب إلى أن تثبت parity واستخدام الواجهة بديلًا معتمدًا. لا حذف/rename للأوامر أو custom IDs ضمن هذا المخطط دون قرار منفصل.

### سجل التحكم الموجود في `cogs/admin.py`

الأمر `/control` يوفر تصنيفًا قائمًا للعمليات، ويُستفاد منه كجرد initial للوحة الجديدة، لا كقائمة صلاحيات معتمدة تلقائيًا:

| الفئة الحالية | عناصر/مخاطر ضمن الجرد |
|---|--- |
| المجتمع `community` | message XP (event)، voice XP (task)، session scheduler، invite listeners |
| الألعاب والغرف `gaming_rooms` | مدخل موحد، reservation/owner lock، cleanup، LFG opt-in، backfill legacy الموقوف |
| صنّاع المحتوى `creators` | stream monitor، auto-archive الخطِر، creator registry/audit |
| الدعم والمتجر `support_shop` | tickets، services/shop attempts، ticket feedback |
| الإشراف والحماية `moderation` | message protection، anti-nuke audit event، lockdown watchdog |
| التشغيل والصيانة `operations` | صحة العملية والمهام/SQLite والصيانة/الترحيلات |

كل عنصر من registry يحتاج أن يظهر: مصدر حالته (env/runtime flag/cog/schema/event/task)، هل يمكن تشغيله أو إيقافه بأمان، prerequisite، confirmation، side effects، وscope (guild/process). بعض الأنظمة الحدثية لا تملك kill switch آمنًا؛ تظل حالة قراءة فقط ولا نضيف لها toggle لمجرد التوحيد.

---

## 14. استضافة BotHosting وشبكة التطبيق (حسب لقطات المالك)

هذه بيانات من الصور التي شاركها المالك وليست فحصًا مباشرًا للحساب:

- Plan: Spark/Free؛ deployment الحالي Python 3.12 + discord.py؛ حد الحساب الظاهر 256MB RAM، 25% CPU، 512MB storage؛ deployment واحد من واحد؛ port واحد من واحد.
- لقطة الاستخدام: نحو 78.5MB memory، 0.1% CPU، 261.1MB disk من الحدود الظاهرة وقت الصورة. الأرقام تتغير؛ لا تعتبر benchmark.
- صفحة Network ports تُظهر public primary port واحدًا للـdeployment. عنوان IP/port لا يكرر في وثائق Git.
- إعدادات الاستضافة تنص صراحةً: يمنع VPN/proxy hosting، reverse proxy وtraffic tunnel؛ لا يجوز استخدام Cloudflare tunnel/ngrok/reverse proxy للتجاوز.
- لا نعرف حتى الآن هل الـprimary port يقبل HTTPS/TLS مباشرة، وهل provider يسمح بتطبيق ويب إداري عليه، ولا إن كان domain/certificate/OAuth callback مدعومًا.

### قرار feasibility

لا نشر عام للوحة حتى يثبت اختبار معتمد:

1. app binds مباشرة للـassigned port ويصل إليه browser من خارج host.
2. HTTPS حقيقي وشهادة موثوقة ونطاق/redirect URI ثابت؛ لا HTTP login على بيانات الإدارة.
3. سياسة BotHosting تسمح web app إدارية مباشرة (دون proxy/tunnel) وعلى الخطة الحالية.
4. تشغيل Discord Gateway + HTTP server على foreground process واحد/نمط supervisor مقبول للمنصة.
5. قياس الذاكرة/CPU/disk بعد تحميل UI وOAuth والـDB؛ يبقى headroom عن limits.
6. استمرار/إعادة التشغيل وsignal handling لا يترك البوت أو الويب يتيمًا؛ خدمة الويب لا تربط `0.0.0.0` بمنفذ غير المخصص.

إذا فشل بند 1–3: لا نشر ويب إداري على هذه الخطة؛ البدائل تتطلب قرارًا جديدًا (لوحة Discord-only أو خطة/استضافة تسمح ويب صراحة). لا نستخدم tunnel/proxy ولا نرفع الخطة أو نغيّر provider تلقائيًا.

### عنوان/شبكة مقترحة

- Inbound: Browser → assigned public host port → web app مباشرة → API services.
- Outbound: Bot → Discord Gateway/REST؛ integrations outbound إلى hosts المسموحة فقط؛ OAuth exchange outbound إلى Discord حسب flow.
- لا فتح منافذ إضافية أو جعل DB port عامًا.
- تأمين routes بHTTPS وOAuth; تحدد الاستضافة عنوان domain/callback. تفاصيل cert renewal/port behavior تُثبت من docs/support قبل production.

---

## 15. اختبارات القبول الشاملة

### نظامي/وظيفي

- Feature matrix تغطي commands/events/components/tasks/flags/permissions/resources/tables/endpoints، بلا عنصر بلا حالة.
- كل flow له success/permission-denied/stale/timeout/retry/idempotency/failure injection.
- Python behavior fixtures تقارن النصوص، embeds، response visibility، API request/effect order، DB rows، role/channel results.
- Tests لصيانة legacy aliases: rename existing ID دون duplicate، وجود target conflict يوقف apply.

### الغرف

- create succeeded + DB failure؛ create response ambiguous؛ member joins during delete; cache miss; deleted channel; DB intent mismatch; unknown member state; one owner across room types.
- أي test للحذف يحتاج current authoritative empty proof؛ otherwise assert **no deletion**.
- لا test live يرسل Discord create/delete؛ fakes/mock boundary فقط.

### أمن/ويب

- OAuth wrong state/replay/expired session/unauthorized user; admin scope escalation; CSRF; XSS; open redirect; session fixation; rate-limit; secret leakage; missing TLS blocks login route.
- ID spoof/duplicate/stale revision/expired preview/block unauthorized guild.
- audit includes actor/target/old/new/reason/outcome and contains no token/PII unnecessary.
- Direct port bind and TLS tested only in isolated environment, not production server first.

### بيانات وتشغيل

- `PRAGMA integrity_check`, `foreign_key_check`, migration rehearsal from each historical phase.
- graceful stop/restart with bot connected and HTTP request active; background task shutdown; DB lock timeout; duplicate process lock.
- load: Discord event burst + image render + web requests on 256MB memory constraint; bounded concurrency and cache.
- accessibility/mobile Arabic RTL, keyboard, clear destructive confirmation, usable low-bandwidth admin panel.

---

## 16. مراحل التنفيذ الكاملة وبوابات التوقف

### المرحلة 0 — جرد كامل وحفظ baseline (لا تغييرات live)

- استخراج آلي لكل command/event/view/modal/custom_id/task/flag/permission/table/config constant/message.
- تعريف `feature-matrix.yaml` و`resource-matrix.yaml` و`settings-catalog.yaml`؛ القيم السرية لا تدخلها.
- read-only snapshot من Discord يسجل IDs، names، types، parent/order، topics/slowmode، roles/positions/color/hoist/permissions، overwrites، persistent message IDs؛ لا يسجل محتوى أعضاء.
- مقارنة snapshot مع config.py, DB ledgers, panels pointers، وتسجيل conflicts للمراجعة.
- جرد سيرفر hosting (RAM/CPU/disk/port/policy/TLS) دون تغيير deployment.
- benchmark Python وخط أساس صورة/SQLite/latency؛ تشغيل tests suite كامل وإثبات SHA.

**بوابة:** مالك يعتمد inventory، القيم الحية، ونطاق اللوحة. أي موارد مجهولة/legacy تبقى دون mutation.

### المرحلة 1 — تصميم لوحة الويب وPoC استضافة

- تصميم UX/API/auth/routing، prototype محلي لا يتصل production.
- فحص direct port، HTTPS/domain/OAuth callback، وسياسة web app على BotHosting؛ لا proxies/tunnels.
- إثبات Discord OAuth مع app test وguild staging إن أمكن؛ لا tokens أو accounts في source.
- اختبار Bot+HTTP server بطريقة process واحدة وresource budget.

**بوابة:** إذا TLS أو السياسة أو الموارد لا تسمح، نوقف نشر web في الخطة الحالية قبل كتابة dashboard متصلة بالإنتاج.

### المرحلة 2 — عقود الأنظمة والطبقات المشتركة

- تحويل config إلى typed catalog (scope, default, validator, restart, risk, source of truth, audit).
- resource IDs stable registry، preview/apply/audit/reconcile service، errors/status enum، feature matrix checks.
- إعداد RBAC وOAuth/session، CSRF/rate limit, audit append-only.
- لا تغير schema إلا migration مستقلة وموافقة؛ لا secret editing عبر UI.

### المرحلة 3 — لوحة read-only

- Overview، resource tree، settings status، rooms states، jobs/schema/health، audit viewing.
- اختبار snapshot freshness وmasking والـRBAC.
- لا API mutation في أول نسخة.

### المرحلة 4 — تعديلات آمنة

- تعديل أسماء فئات/قنوات/رتب، channel topics/slowmode، dynamic room naming templates، دون تعديل permissions/delete.
- preview→confirm→apply by IDs→audit→reconcile; stale/error recovery.
- تجربة على test guild ثم مورد تجريبي واحد قبل الإنتاج.

### المرحلة 5 — لوحة إعداد الأنظمة

- تقديم الإعدادات runtime-safe per guild؛ startup flags read-only أو restart workflow.
- فعل controls الحالية وفق schema/preflight/owner confirmation. إبقاء flags disabled كما هي حتى قرار لكل flag.

### المرحلة 6 — نقل واجهات الإدارة والأنظمة الأقل خطورة

- panels/overview/read-only records، then onboarding/community/creator read-only, مع slash command parity.

### المرحلة 7 — الاقتصاد والتذاكر والمحتوى

- معاملات XP/shop/tickets، outbox/content, receipt parity, no duplicate notifications.

### المرحلة 8 — الغرف والإشراف وإدارة السيرفر الحساسة

- state machine، full failure injection، independent security review; لا automated deletion/migration حتى اجتياز البوابة.

### المرحلة 9 — Rust migration/cutover (قرار منفصل)

- PoC performance vs optimized Python، انتخاب Discord/SQLite libs، gradual feature slices. لا duplicate production token. لا حذف Python tests قبل parity.

### المرحلة 10 — الإطلاق والاسترجاع

- خطة staging/cutover/rollback خاصة بـBotHosting وHTTPS بعد إثبات الامتثال. Backup provider snapshot قبل/بعد؛ restore drill. البدء بدخول founder فقط ثم إدارة مفوضة. مراقبة resource limits.

---

## 17. القرارات التي لم يُحسمها المالك بعد

تُترك كـ`pending` ولا نفترض جوابًا:

1. هل Rust migration مستهدف نهائيًا بعد PoC أم إعادة التصميم تكون مستقلة أولًا؟
2. ما النطاق المطلق لأهداف performance (RSS/CPU/startup) على BotHosting؟
3. هل تستضيف الخطة الحالية HTTPS مباشرة على assigned port، وتسمح لوحة إدارية؟
4. هل اسماء الفئات والقنوات والأدوار الحالية مجرد defaults قابلة للتعديل دون تغيير افتراضي؟ (الخطة الحالية: نعم، لا rename آلي عند أول دخول.)
5. هل تريد تغيير permission overwrites من الويب أم إدارة الاسم/الوصف فقط في المرحلة الأولى؟ (التوصية: الاسم/الوصف أولًا؛ permissions شاشة منفصلة لاحقًا.)
6. هل مطلوب دعم سيرفر واحد فقط كما في strict guild lock أم multi-guild مستقبلًا؟
7. ما مهلة الاحتفاظ بالتذاكر/transcripts وسجلات الأعضاء؟ لا نغيّر الاحتفاظ الحالي دون سياسة.
8. سياسة التعامل مع الغرف الصوتية القديمة والـlegacy resources بعد snapshot؛ لا حذف تلقائي.

---

## 18. Definition of Done للخطة قبل كتابة production dashboard

- [ ] feature matrix generated and reviewed؛ كل أمر/حدث/زر/مهمة له owner/status/test.
- [ ] resource matrix live IDs/snapshot موجودة ومراجعة؛ لم تُخمن صلاحية أو غرفة.
- [ ] settings catalog يغطي environment, config constants, database config, host settings، ويخفي الأسرار.
- [ ] role/permission matrix وintents matrix موافق عليهما.
- [ ] جميع الرومات الثابتة والديناميكية وtemplates/limits/cleanup states موثقة.
- [ ] router/host route/direct port/TLS/OAuth callback confirmed against BotHosting policy.
- [ ] prototype read-only يشتغل محليًا وRBAC works; لا اتصال بproduction DB.
- [ ] rename operation مجرب على test guild مع conflict/timeout/recovery.
- [ ] tests parity/failure injection والـbackup/restore strategy جاهزة.
- [ ] لا تغيير في إنتاج، IDs، permissions، schema، hosting دون خطة منفصلة وموافقة.

---

## 19. مراجع ملفية لمصدر الحقيقة

| الموضوع | مصدر الكود الحالي |
|---|--- |
| أسماء الرتب/الفئات/القنوات/topics/slowmode/roles/countries/games/flags | `config.py` |
| startup/env validation | `settings.py`, `.env.example` |
| Gateway/intents/setup/hooks/commands | `bot.py` |
| Cogs/behavior/commands/views | `cogs/*.py` |
| SQLite schema | `db/schema.py`, `db/migration_runner.py`, `migrations/*.sql` |
| room ids/intents/reservations | `db/room_instances.py`, `db/room_control.py`, `db/temp_voice_deletion.py`, `game_room_reservations.py`, `game_room_identity.py` |
| permissions/admin controls/reconcile/wipe | `cogs/admin.py`, `db/control_access.py`, `db/admin_reconciliation.py`, `db/wipe.py` |
| network/content validation/outbox | `safe_source_fetch.py`, `content_validation.py`, `content_outbox.py`, `content_publisher.py`, `content_sync.py` |
| panel identity/render/fingerprint | `cogs/panels.py`, `panel_publish_store.py`, `panel_style.py`, `panel_image.py`, `image_resources.py`, `bidi_utils.py` |
| logs/cache/health | `runtime_logging.py`, `runtime_cache.py`, `runtime_health.py`, `main.py` |
| user-visible text and safe copies | `config.py`, `tests/test_text_catalog.py`, `tests/test_arabic_only_copy.py` |

**مبدأ الصيانة:** لا تُكتب نسخة يدوية متباعدة من الإعدادات. يولّد الجرد catalog من هذه الملفات، ويُراجع يدويًا؛ أي إعداد جديد يتطلب schema/permission/test/update للوحة قبل قبوله.

---

## 20. صلاحيات القنوات حسب defaults الكودية

هذه القواعد مثبتة في `config.py` وسياسات setup/fixperms؛ ليست بديلًا عن قراءة live overwrites لكل ID:

- `PUBLIC_CHAT_LOCKDOWN=True`: القنوات العامة والثريدات العامة مقفولة للأعضاء للكتابة الحرة؛ التفاعل عبر البوت/الأزرار والمودالات، والكتابة في الغرف المؤقتة والمساحات الخاصة المصرح بها.
- الحد الأدنى لـ`@everyone`: `read_message_history`, `use_application_commands`. الاستثناءات المفتوحة للزائر قبل التحقق حسب الكود: القوانين والتحقق فقط.
- `READONLY_CHANNELS`: القوانين، الترحيب، الرتب، مدخل غرف الألعاب، المتجر، التذاكر، مدخل الغرف الذكية، الإعلانات، المستويات، أخبار الألعاب، الألعاب المجانية.
- `INHERIT_CHANNELS`: الدردشة العامة، الأوامر، التعارف، الاقتراحات، شات الألعاب؛ تستمد صلاحيات أعضاء السيرفر من الفئة بدل overwrite مكرر.
- `LEVEL_ROLE_PERMS`: Verified = read history/add reactions/application commands/connect/speak/stream/voice activation؛ Active = تغيير nickname؛ Veteran يضيف external emojis؛ Brotherhood وLegend يضيفان attach files/embed links وفق تعريفات الكود.
- `MENTIONABLE_ROLES` فارغ default؛ جميع الرتب العادية mentionable false ما لم يفوض المؤسس أسماء محددة.
- permission settings لا تُشتق من أسماء الرتب وحدها. أي تعارض بين role overwrite وcategory overwrite يعرض كـeffective-permissions diff قبل تعديل.

**مصفوفة live المطلوبة:** صف لكل role/channel/`@everyone` target مع allow/deny/inherit per permission، source (category/channel), visibility, send, history, attach/embed, reactions, connect/speak/stream, create/manage threads, mention roles, manage messages, application commands. تُلتقط دون تطبيق إصلاح.

---

## 21. كل المهام الدورية المعروفة وجدول التشغيل

المواعيد التالية defaults من `tasks.loop`/`config.py`; قد تكون بعض المهام تعمل فقط إذا توافرت feature/schema prerequisites:

| المهمة | المعدل المعروف | الوظيفة/الأثر |
|---|---:|--- |
| `voice_xp_task` | كل 60 ثانية | XP للفويس وقد يغيّر رتبة مستوى |
| `stats_task` | كل 900 ثانية | تحديث عدّاد/إحصاءات الأعضاء |
| `auto_slow_task` | كل 60 ثانية | ضبط slowmode وفق معدل النشاط للقنوات المحددة |
| `purge_expired_task` | كل 24 ساعة | تنظيف صفوف انتهت صلاحيتها إذا `PURGE_EXPIRED_ENABLED=1` |
| `mvp_spotlight_task` | كل ساعة | تسوية/إعلان MVP مع run ledger؛ يمنع تكرار المكافأة |
| `memory_janitor_task` | كل 30 دقيقة | تقليم الذاكرة/cache process-local |
| `presence_rotator_task` | كل 75 ثانية | تدوير presence النصي للبوت |
| `daily_operations_task` | كل 15 دقيقة | ملخص العمليات؛ نشره عند flag وساعته وإيصال اليوم |
| `lockdown_watchdog` | كل 60 ثانية | متابعة حالة raid/lockdown وفكها بعد الشروط والهدوء |
| `free_games_task` | كل 900 ثانية | اكتشاف العروض؛ النشر محمي بالflag/outbox |
| `guarded_content_task` | كل 30 دقيقة | مزامنة مصادر محتوى مفعلة فقط |
| `member_content_notifications_task` | كل 30 دقيقة | DM للأعضاء المشتركين opt-in فقط |
| `temp_voice_cleanup` | كل 30 ثانية | cleanup مشروط بمصدر الحقيقة وحالة الغرفة |
| `smart_room_cleanup` | كل 30 ثانية | cleanup للـsmart-room state |
| `guarded_room_cleanup` | كل 10 ثوانٍ | تنظيف محروس بالreservation/intent/schema |
| `game_room_cleanup` | كل 10 ثوانٍ | تنظيف غرف ألعاب إذا feature path محروس ومسموح |
| `session_scheduler_task` | كل 45 ثانية | تذكيرات الجلسات وحالة المواعيد |
| `stream_watch_task` | tick 60 ثانية | فحص البث وفق per-platform intervals |

كل مهمة في اللوحة تعرض: enabled/disabled source, last start/finish, duration, last result, next run, schema prerequisites, pending side effect count, restart behavior. لا يظهر toggle إذا لا يمكن إيقاف الحدث الجاري safely. لا يسمح بspawn task متكرر عند refresh أو reconnect.

---

## 22. تفاصيل إضافية لكل setting catalogue

### 22.1 أسماء النظام والهوية

- Server names: `SERVER_NAME` المزخرف و`SERVER_NAME_PLAIN`; لا يبدّل الشعار/العلامة أو asset.
- `CREATOR_SIGNATURE`, brand normalization, RTL/LTR tools؛ نقل النصوص إلى catalog لا يغير punctuation أو user-facing copy دون موافقة.
- `PANEL_COLORS`, `PANEL_*` style helpers؛ ألوان المنصات والقوالب ثابتة في source ما لم يصرح المالك بتحريرها.

### 22.2 أنظمة التواصل والوقت

- الزمن الأساسي `Africa/Cairo`، مع Discord timestamps التي تظهر محليًا لكل عضو؛ أوقات المواعيد تُقرأ بتوقيت القاهرة وتتحول للعرض عبر Discord.
- الآليات التي لا تملك وقتًا موحدًا تستخدم timezone-aware values؛ كل daily rollover/weekly/monthly keys يختبر حول daylight saving time المصري.
- قنوات media الحالية domains المسموحة: YouTube, Twitch, Kick, TikTok, Medal, Outplayed, Streamable, Imgur, Tenor, Giphy, Gfycat, Discord CDN, X/Twitter, Reddit, Bluesky, Steam images, Instagram/Facebook؛ extensions `.png/.jpg/.jpeg/.gif/.webp/.mp4/.mov/.webm/.mkv`. المطابقة تكون hostname boundary لا substring.

### 22.3 الإعلانات والمنشورات

- `LIVE_COOLDOWN_SECONDS=14400` لكل منصة للإعلان اليدوي.
- gamerpower poll 900s, max3 posts/pass.
- `CAPTCHA`: lifetime120s, cooldown5s, lockout600s, process capacity2048.
- public reports 600s، ephemeral bot replies 120s، welcome card 900s؛ الألواح الثابتة لا تُحذف بهذه المؤقتات.
- `/daily`, `/intro`, `/welcome greet`, `/suggestion`, `MVP` لكل منها receipt/cooldown/unique key حسب store modules؛ يجب أن تظهر مدة/limits الدقيقة في generated settings matrix من `config.py` وDB constraints.

### 22.4 الاقتصاد والدعوات كاملةً

دعوات tiers وXP لكل عضو فعلي: `founder=120`, `staff=100`, `streamer=100`, `vip=100`, `ladies=85`, `clan=80`, `legend=80`, `brother=65`, `member=50` لكل دعوة حقيقية؛ الرسائل والثيم والألوان والbadges كاملة في `INVITE_TIERS`. لا تصرف نقاط على fake/left غير مؤهل وفق السلوك الحالي، وتستخدم milestones `5→300 XP`, `15→900`, `30→2000`.

### 22.5 ألوان الأدوار الخاصة

الألوان الافتراضية تُقرأ من `STAFF_ROLE_DEFS` و`SPECIAL_ROLE_DEFS` في §6. أسماء الدور ولونه وظهوره لا تغير permissions؛ `hoist`, `mentionable`, role order وpermission bits حقول منفصلة في model والـaudit.

---

## 23. Snapshot فعلي للسيرفر — قالب المطلوب قبل أي تطبيق

لا تملأ هذه الخانات بالتخمين. يولد report من Discord read-only/DB snapshot قبل مرحلة تغيير الاسم:

```yaml
guild:
  id: redacted-in-docs
  name: observed-at-snapshot
  snapshot_at: ISO-8601
  bot_application_id: redacted-in-docs
categories:
  - id: discord-snowflake
    name: observed-name
    position: integer
    permissions_hash: sha256
channels:
  - id: discord-snowflake
    type: text|voice|category|forum|stage|announcement|other
    name: observed-name
    parent_id: discord-snowflake|null
    position: integer
    topic: captured-or-redacted
    slowmode_seconds: integer
    bitrate/user_limit/rtc_region: observed-if-applicable
    permission_overwrites: [{target_id, target_type, allow_bits, deny_bits}]
    members_present: count-or-unknown
    managed_by_bot: true|false|unknown
    logical_key: matched-key-or-unresolved
roles:
  - id: discord-snowflake
    name: observed-name
    position: integer
    color: hex
    hoist: bool
    mentionable: bool
    managed: bool
    permissions_bits: integer
    logical_key: matched-key-or-unresolved
panels:
  - channel_id: snowflake
    message_id: snowflake
    logical_key: key-or-unresolved
    fingerprint: digest
rooms:
  - category_id/voice_id/text_id: snowflakes
    room_kind/game/mode/owner: captured-if-known
    occupancy: confirmed-empty|occupied|unknown
    reservation_state: recorded|reserved|unknown|none
```

لا تُضمّن أسماء الأعضاء أو transcript/message bodies إلى وثيقة الخطة. إذا انكشف token/secret أثناء snapshot، يوقف التصدير ويعالج التسريب خارج Git.

---

## 24. سياسة تمييز «موجود / planned / legacy / disabled / unknown»

كل عنصر في catalog له حالتان منفصلتان: حالته في source، وحالته في production snapshot.

- `active`: موجود ومفعّل ومثبت باختبار/حالة تشغيل.
- `planned_default`: موجود كتعريف default لكن قد لا يكون منشأ على Discord.
- `legacy_compat`: تعرفه خريطة migration ولا يُنشأ كوجهة جديدة.
- `disabled_by_default`: كود/flag متوفر لكنه مغلق؛ لا يتحول نشطًا بمجرد ظهوره في لوحة.
- `retired_pending_review`: موصوف كمتقاعد أو cleanup target؛ لا حذف قبل إثبات inventory وقرار المالك.
- `unknown`: تعذر حسم المورد/المستخدم/الأثر؛ يمنع destructive action.
- `unavailable`: فشل read بسبب permission/cache/API؛ لا يعامل كغياب مورد.

هذا الفصل يمنع الخلط بين `CH_VOICE_MAIN` الموجود في source للتوافق وبين voice live قائم، وبين reserved room وبين قناة Discord مؤكدة.

---

# الملحق (د): دمج المسار التقني لنقل Python إلى Rust

هذا الملحق يضم المتطلبات التقنية لخطة `RUST_MIGRATION_PLAN.md` داخل الوثيقة الموحدة. هو اتجاه مرشح للمراجعة؛ المكتبات والأهداف الرقمية أدناه **غير معتمدة بعد** حتى يجتاز الـPoC ويختارها المالك.

## د.1 الهدف وحدود النقل

- لا نسخ حرفي لـ`bot.py` إلى ملف Rust واحد. الهدف إعادة بناء طبقات واضحة مع parity لكل سلوك معتمد، وربط لوحة الويب بالنظام نفسه دون نسخ قواعد العمل.
- SQLite والمخطط الحالي يبقيان كما هما في أول النقل. أي migration schema مستقلة بقرار منفصل، ولا تخلط نقل اللغة بتغيير البيانات.
- تبقى Python suite مرجعًا إلى أن تُنقل عقود المجال واختباراتها وتنجح parity؛ لا يُحذف Python path أو tests لمجرد أن Rust يترجم.
- يتقدم العمل بشرائح وظيفية صغيرة، ولا تتصل نسختان إنتاجيتان بالتوكن نفسه بالتوازي.
- جميع flags المعطلة افتراضيًا تبقى معطلة. لا حذف تلقائي ولا تغيير صلاحيات/intents من أجل تسهيل المكتبة.

## د.2 بنية Rust المرشحة

```text
rust-bot/
├── Cargo.toml                   # Workspace وإصدارات موحدة
└── crates/
    ├── bot-app/                 # Bootstrap, lifecycle, DI, task supervision
    ├── discord-adapter/         # Gateway, REST, commands/components/interactions
    ├── domain/                  # سياسات وقواعد لا تعتمد على Discord/SQLite
    ├── storage-sqlite/          # repositories, transactions, schema parity
    ├── integrations/            # HTTP sources, SSRF policy, outbox
    ├── panel-renderer/          # Arabic shaping, BiDi, logo, images/GIF
    └── test-support/            # SQLite fixtures, Discord fakes, record/replay
```

يمكن دمج crates في PoC لتقليل التعقيد، لكن حدود الاعتماد تبقى: `Discord adapter → application/domain → storage/integrations`. لا تستورد طبقة التخزين مكتبة Discord.

- `tokio` هو المرشح غير المتزامن، مع `JoinSet`, `CancellationToken`, قنوات `mpsc` محدودة السعة وbackpressure، ومشرف jobs مع restart/backoff.
- أخطاء typed للمجال (validation, permission, conflict, retryable Discord, storage) ثم رسائل عربية آمنة؛ لا `unwrap()` في مسارات التشغيل/المدخلات/Discord/SQLite.
- `#![forbid(unsafe_code)]` افتراضيًا لكل crate؛ الاستثناء يحتاج دليل PoC ومراجعة.
- secrets تُغلف بنوع يمنع الطباعة، ويمنع تضمين قيمها في errors/Debug/tracing.
- المهام الثقيلة للصورة/الضغط تُشغل بحد تزامن؛ لا spawn غير محدود ولا task غير مسجلة.

## د.3 اختيار Discord library — PoC وليس قرارًا مسبقًا

تُقارن `Serenity`, `Twilight`, و`Poise` (Poise فوق Serenity) على نسخة test bot/guild ومع واجهات نحتاجها فعليًا:

- Gateway reconnect/resume، privileged intents، slash/context commands.
- buttons/selects/modals، ephemeral/defer/follow-up، persistent components/custom IDs.
- Discord HTTP rate limits، retries، permissions، audit events، lifecycle shutdown.
- دعم Discord API الجديد، استقرار API، نشاط الصيانة، تراخيص/dependencies، حجم binary/RSS ووقت التطوير.

PoC يثبت على الأقل: بدء واتصال/إيقاف نظيف، command تجريبي، button/modal قديم، ومعالجة stale interaction/reconnect. لا benchmark مصغر يختار المكتبة وحده.

## د.4 SQLite وملكية البيانات

المرشحان في PoC:

1. `SQLx` مع SQLite، بعد اختبار offline/build reproducibility وtransaction behavior.
2. `rusqlite` بعامل/كاتب مخصص (أو `tokio-rusqlite`) يناسب نموذج الكاتب الواحد و`BEGIN IMMEDIATE`.

تُقارن الخيارات في معاملة متزامنة وأثرها على event loop والـWAL، مع نفس ملف schema. تثبت الاختبارات `journal_mode`, `busy_timeout`, `foreign_keys`, `synchronous`, `cache_size`، rollback، unique conflicts، WAL recovery، locking under 2–N concurrent requests.

- Python writes → Rust reads، وRust writes → Python reads، لكل جدول/قيمة مهمة أثناء فترة rollback.
- لا يكتب Rust enum/JSON/timestamp encoding جديدًا لا تفهمه Python أثناء فترة الرجوع المضمونة.
- بعد كل سيناريو parity: row counts، `sqlite_master` schema fingerprint، `integrity_check`, `foreign_key_check`، receipts والأرصدة/XP والـintents.
- النسخ الحي يستخدم SQLite online backup API أو `VACUUM INTO`؛ لا نسخ ملف DB/WAL عشوائيًا.

## د.5 صورة العربية والـrenderer

تجربة renderer تجري قبل نقل لوحة production:

- مرشحون: `cosmic-text`/`rustybuzz` لتشكيل العربية وBiDi، `tiny-skia` أو `resvg` للرسم، `unicode-bidi`، و`gif` للحركة. `fontdue` أو `ab_glyph` للمقاييس فقط، لا يُفترض أنه يشكّل العربية.
- استخدام خطوط وأصل `assets/cb_logo.png` الحاليين مع إثبات اتجاه عربي/إنجليزي مختلط، أرقام، URLs، Markdown، mentions، truncation/overflow، حد ارتفاع/حجم.
- مقارنة golden images بصورة perceptual diff/SSIM مع threshold واضح؛ مراجعة RTL بشرية. تطابق البكسل الكامل ليس شرطًا إذا تغير shaping engine؛ تكافؤ النص/القراءة/الترتيب والشعار شرط.
- caching بصمة محتوى bounded، حد bytes/entries/concurrency، وعدم مضاعفة assets الثقيلة في ذاكرة 256MB.

## د.6 معايير الأداء وخطوط المقارنة

الأهداف المقترحة من المسودة **نقطة نقاش وليست التزامًا**:

- −25% ذاكرة idle/peak.
- −20% CPU محليًا تحت حمل قابل لإعادة الإنتاج.
- p95 لزمن المعالجة الداخلي لا يتدهور أكثر من 5%.
- صفر تراجع في الوظائف/الاستقرار/الأمان/الرسائل.

لا قرار Rust قبل ثلاثة أذرع بنفس البيانات والسيناريو والجهاز:

1. Python الحالي (baseline SHA مجمد).
2. Python محسّن دون تغيير السلوك: قياس cache/member loading، intents بعد إثبات الاستخدام، queries/indexes، `bot.py` hot paths، bounded caches/tasks، panel image fingerprint caching، وإمكانية uvloop فقط إذا platform يسمح.
3. Rust PoC/الشريحة المقابلة.

تُضاف الميزانيات المطلقة بعد قياس host: RSS absolute/peak، idle CPU، cold-start، حجم binary/assets، أحداث/CPU لكل ألف حدث، DB lock time، صورة اللوحة، وHTTP route cost. تُكرر القياسات خمس مرات على الأقل ويُسجل median/spread؛ يُفصل زمن شبكة Discord عن زمن المعالجة الداخلية.

أدوات مرشحة: Python `py-spy`, `memray`/`tracemalloc`, `cProfile`; Rust `criterion`, `hyperfine`, `tokio-console`, `dhat`/`heaptrack`, `cargo flamegraph`. CI performance budgets تنبه ولا تخلط benchmark الشبكة العامة باختبارات الوحدة.

## د.7 نموذج نشر شرائح النقل

المنع الحالي لتشغيل نسختين production بالتوكن نفسه يجعل البناء المرحلي غير مساوي لنشر مرحلي. الخيارات تظل مفتوحة في ADR-001:

| الخيار | وصف/استخدام | شرط/مخاطرة |
|---|---|---|
| Cutover واحد نهائي | اكتمال parity ثم تبديل runtime مرة واحدة | بسيط تشغيلًا؛ ظهور أخطاء متأخر |
| Shadow/test bot | تطبيق وغuild اختبار منفصلان أو محاكاة traffic بلا إنتاج | يختبر Discord الحقيقي دون تكرار الإنتاج؛ يحتاج test app/guild |
| Sidecar/FFI | إبقاء Python Gateway ونقل جزء ثقيل ثابت القياس إلى Rust | لا يوفر ذاكرة العملية كاملة، يزيد التعقيد؛ يُستخدم فقط إذا benchmark يبرره |

لا تشغيل متوازٍ للتوكن الإنتاجي. القرار يعتمد على قياس المرحلة 0 وPoC والاستضافة؛ اقتراح sidecar ليس قرارًا تلقائيًا. لوحة الويب direct-port على BotHosting لها بوابة TLS وسياسة منفصلة في §14.

## د.8 ترتيب الشرائح التقنية

يتقاطع هذا مع مراحل §16 ولا يستبدلها:

1. inventory آلي لكل command/event/component/task/flag/permission/table/endpoint.
2. workspace وPoCs للمكتبات، SQLite، renderer، HTTP/OAuth، graceful shutdown على resource budget.
3. Domain helpers الخالصة: normalization، policy، progression math، URL validation مع parity fixtures.
4. storage repositories ومعاملات، schema read-only parity، ثم checks/rollback.
5. read-only/member surfaces واللوحات الثابتة، مع persistent components والـmarkers/fingerprints.
6. XP/invites/daily/social والعمليات التي تحتاج idempotent receipts.
7. غرف الصوت/الحجوزات/التنظيف بعد state-machine/failure injection ومراجعة أمنية مستقلة.
8. moderation/tickets/shop/setup/management، بعدها integrations/outbox واحدة تلو الأخرى.
9. اكتمال parity، review الأمني، قرار الأداء، خطة staging/cutover/rollback المنفصلة.

كل شريحة تسلم PR صغيرًا بعقود واختبارات وDB effect parity وDiscord request record/replay، ولا تنتقل للشريحة التالية إن بقي unexplained behavior.

## د.9 جودة CI وأدوات الاختبار المرشحة

- Rust: `cargo fmt --check`; `cargo clippy --workspace --all-targets -- -D warnings`; `cargo test --workspace`; `Cargo.lock`; `rust-toolchain.toml` وMSRV؛ `cargo-deny`/`cargo-audit`؛ secret scan/SBOM.
- اختبارات المجال: unit/property/fuzz لـXP/رصيد/normalize/URL; `proptest`, `cargo-fuzz`.
- snapshots: نصوص/embeds/images عبر `insta` أو golden images؛ `cargo-llvm-cov` للـdomain؛ `cargo-mutants` للحسابات/الغرف/المعاملات الحساسة.
- Discord adapters: fake HTTP/Gateway، `wiremock` أو server mock، interactions stale/defer/response/rate limits.
- record/replay: تسجيل sanitized HTTP requests من Python (route/body/order) وإعادة فحص semantics في Rust على 3 أوامر على الأقل؛ لا tokens/member data داخل fixtures.
- Failure injection: DB/Discord/HTTP timeout، Discord effect نجح والـDB فشل، crash قبل/بعد commit، cancellation، duplicate event، race، unknown room result.
- Python suite تظل بوابة parity حتى موافقة مالك على تقاعد كل مجال واختباراته.

## د.10 معايير Go/No-Go

لا يبدأ production port حتى:

- baseline Python الحالي + Python المحسن موثقين ومجمدين SHA.
- جرد الفيتشرز والـlive Discord resources مكتمل reviewed؛ كل عنصر migrated/excluded/replaced بقرار واضح.
- مكتبة Discord وSQLite driver وrenderer محددة بـADR بعد PoC لا بالتفضيل النظري.
- database read/write parity في الاتجاهين وrecovery drills ناجحة.
- أهداف الأداء المطلقة والنسبية و«لماذا Rust؟» يوافق عليها المالك، وتظهر قيمة تشغيلية بعد مقارنة Python المحسن.
- لوحة الويب ونموذج الاستضافة والسياسات لا تتعارض مع migration/cutover.
- مفاتيح الصلاحيات والـintents والـflags تطابق current behavior؛ لا Secrets أو Discord writes حية في CI.
