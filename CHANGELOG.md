# سجل التغييرات

يوثق هذا السجل التغييرات المهمة للمستخدم والتشغيل من وقت إنشائه؛ ليس قائمة شاملة بالتاريخ الأقدم. التفاصيل الكاملة في تاريخ Git وطلبات الدمج و[حالة التسليم](docs/DELIVERY_STATUS.md). عند أي تغيير جديد أضف مدخلًا واضحًا، وحدّث README والوثائق المتأثرة إذا تغير السلوك أو الإعداد أو القيود.

## غير منشور | Unreleased

- تحسين حجز snapshot الطوارئ وتحديث حالتها بمعاملات تمنع استبدال سجل أحدث، وتسجيل الحاجة للمراجعة قبل طلبات فك الطوارئ.
- إعادة فحص فترة الهدوء قبل الفك التلقائي، وقصر إعادة المحاولة اليدوية بعد فشل جزئي على القنوات غير المؤكدة.

- حفظ عداد مخالفات الألفاظ بمعاملة واحدة، وتحديث نشاط الطوارئ دون استبدال الإعدادات الأحدث بنسخة قديمة.
- إيقاف إعادة طلب فك الطوارئ الفاشل مباشرة وتعليق إعادة المحاولة المجدولة بعد تسجيل الحاجة لمراجعة القنوات، مع الحفاظ على snapshot الاسترجاع.

- توضيح أن `/clearwarn` بلا رقم يمسح الإنذارات وسجل مخالفات الألفاظ، وتنفيذ الحذفين بمعاملة واحدة مع اختبار التراجع عند الفشل.

- تصحيح مسار `cfg_update` الفعلي ليستخدم معاملة SQLite واحدة، مما يمنع فقدان تحديثات متزامنة بين مستخدمي هذا المسار، بما فيها حجز snapshots القفل اليدوي. المسارات القديمة التي تحفظ نسخة إعدادات كاملة ما زالت تحتاج مراجعة.

- تحسين `/clear` و`/slowmode` برسائل عربية وإنجليزية، وتوضيح أن حذف الرسائل قد يكون جزئيًا عند الفشل، مع عدم إعادة المحاولة تلقائيًا وإضافة تسجيل إداري بأفضل جهد عند النجاح.

- تحسين `/mute` و`/unmute`: استجابة مبكرة، وتمييز نقص الصلاحية عن نتيجة Discord غير المؤكدة، وحدود للإشعار الخاص وسبب سجل التدقيق، مع وصف عربي وإنجليزي.

- تحسين `/kick` و`/ban`: استجابة مبكرة، مهلة للإشعار الخاص، وحدّ لأسباب سجل التدقيق، ورسالة حذرة عند غموض نتيجة Discord بدل ادعاء النجاح أو إعادة المحاولة تلقائيًا.

- تصحيح رقم الإنذار المعروض ليتطابق مع المعرّف المستخدم في `/clearwarn`، وتأجيل رد `/warn` قبل إرسال الخاص والتمييز بين رفض الإرسال والنتيجة غير المؤكدة.
- توضيح سجل الإنذارات ورسائل الطرد والحظر قبل التنفيذ، وإضافة الإنجليزية لبعض أزرار دليل الإدارة.

- حماية سجلات `/lock` من الاستبدال أو الطرد، وحجز `/unlock` لمنع المحاولة المتزامنة أو إعادة محاولة نتيجة مجهولة؛ الحالات المتوقفة تحتاج مراجعة إدارية.
- توضيح نجاح `/raidmode` الجزئي، وتصحيح بعض أدلة صلاحيات الإدارة ورسائل التفعيل والدعوات والغرف وإخفاء التفاصيل التقنية من خطأ تغيير اسم الروم.

- حفظ ملفات التذاكر والصفقات المرفقة وبيانات الإيمبد داخل ZIP محدود مع السجل؛ تُترك القناة للمراجعة إذا تعذّر نسخ المرفقات أو تجاوزت الحدود. هذا ليس نسخة احتياطية مستقلة.

- حماية ترقية رابط الدعوة من الكتابة فوق رابط أحدث، والاحتفاظ بإحصاءات الدعوة التي تغيرت أثناء الإنشاء.

- عند ترقية رابط دعوة شخصي، حفظ الرابط الجديد وتحديث التتبع في معاملة قبل محاولة إلغاء الرابط القديم؛ فشل الكتابة لا يلغي الرابط القديم.

- منع حذف تذكرة أو صفقة يتجاوز سجلها 500 رسالة بعد حفظ سجل ناقص؛ تبقى للمراجعة والأرشفة اليدوية. الروابط والمحتوى غير النصي ما زالت تحتاج وسيلة أرشفة مستقلة.

- إيقاف إغلاق التذاكر والصفقات عند تعذّر التحقق من حالة الإغلاق أو حجزها في قاعدة البيانات، بدل الاستمرار إلى حذف القناة.

- منع تجاوز حد محاولات CAPTCHA بإصدار صورة جديدة؛ الأخطاء تُحتسب عبر الصور حتى النجاح أو انتهاء مدة الاحتفاظ. قد تُحتسب أخطاء المستخدم الشرعي عبر عدة صور أيضًا.

- منع إعادة إرسال transcript تلقائيًا عندما تكون نتيجة Discord مجهولة، وتأجيل إلغاء طلب الستريمر المعلق حتى تأكيد حفظ السجل مع رفض تغير الحالة المتزامن. عند امتلاء CAPTCHA لا تُطرد حالات قفل أو تحديات نشطة؛ قد تظهر رسالة انشغال إذا امتلأت كل السعة بحالات محمية. حالة CAPTCHA ما زالت محلية للعملية.

- متابعة حماية الأدلة والصفقات: عدم حذف قناة التذكرة أو الصفقة عند تعذّر تأكيد حفظ السجل، وإبقاء حالة lifecycle مجهولة للمراجعة عند توفرها؛ تأخير تسجيل إغلاق الصفقة حتى تأكيد حذف القناة، واستخدام مقارنة شرطية قبل حفظ تأكيد الصفقة، والاحتفاظ بسجل الخدمة عند غموض نتيجة نشر البطاقة. لا يحل ذلك حد 500 رسالة أو نسخ المرفقات أو كل حالات النشر المجهول؛ لم يختبر على Discord حي.

- متابعة جزئية لجرد المراجعة: استئناف فحص بث الستريمر بعد مهلة الفشل، والاحتفاظ بحالة استعادة الطوارئ عند غياب القناة من الكاش، وعدم حذف فويس ثابت ظاهر أنه مشغول أو حالة أعضائه غير معروفة، وإخفاء تفاصيل بعض أخطاء التفعيل والدعوات، وتصحيح تحذير مهمة التفاعل المتأخر. اختبارات XP تقبل ترتيبي معاملات SQLite الصحيحين وفق السياسة الحالية؛ لم تتغير سياسة الرصيد. الحماية المعتمدة على الكاش لا تمنع تغيّر الإشغال بعد الفحص، وباقي جرد المشاكل لم يُنجز. لا اختبار Discord حي أو نشر.

- مسح شامل فعلي في `/wipe` بقرار معتمد من المالك: الإيموجي والستيكرز وأصوات الساوندبورد والدعوات لم تعد «متحافظ عليها عمدًا» — تُحذف كلها أثناء المسح مع تصفير شاشة الترحيب وOnboarding وتصفير مراجع القنوات القديمة في إعدادات السيرفر (AFK/النظام/القوانين/تحديثات المجتمع/widget/safety alerts) بحيث لا يبقى أي مورد قديم يلمسه `/setup` بإعادة تسمية أو دمج بعد المسح؛ التقرير النهائي أصبح مفصّلًا بصدق لكل نوع (قنوات/ثريدات/فعاليات/فلاتر/رتب/إيموجي/ستيكرز/ساوندبورد/دعوات/ويبهوكس + ما اتظفّت)، وأي عنصر يفشل حذفه يُحسب في المحفوظات ويظهر بالعدد الصريح. أُضيف `tests/test_wipe_full_cleanup.py` (3 اختبارات انحدار). محليًا: 1335 اختبار + 127 subtest نجحوا، Ruff 0.15.7 نظيف، compileall سليم.
- استكمال الخطة المعتمدة بعد مراجعة نسخة GitHub: **توزيع الأقسام حسب ما اتُّفق عليه** أصبح مطبقًا فعليًا في `/setup` و`/update` وكل نقاط الفحص — `💬 General` يحمل القنوات العامة السبع (general-chat/commands/invites/introductions/media-hub/suggestions/member-count)، `🌐 Community` يقتصر على مدخلا إنشاء الروومات (game-rooms + hangout-rooms) و**كل الروومات الديناميكية (ألعاب وترفيه) تتولد فيه** (نُقل مولّد غرف الفرق من Gaming إلى Community)، `🎮 Gaming` قنوات نصية فقط. أُضيف `CATEGORY_CHANNEL_PLAN` في `config.py` كمصدر وحيد للحقيقة (26 قناة على 8 أقسام) يستهلكه `/setup` و`/update` و`/update preview_structure` ومستمع الروومات والتدقيق النهائي بدل الخرائط اليدوية المتفرقة. أُضيفت **مرحلة تدقيق نهائية في آخر `/setup`** (`final_structure_audit`): تتحقق من مواضع الخطة المعتمدة، تعيد فرض صلاحيات الأقسام والقنوات المتخصصة بنفس منطق `/fixperms`، تربط AFK، وتُظهر النتيجة في تقرير `/setup` — لا أخطاء صامتة. صُحّح انحراف في `preview_gateway_permissions` كان ما زال يتوقع المصيدة مخفية عن `@everyone` رغم أن الخطة الجديدة تجعلها ظاهرة للقراءة فقط، وكُيّفت الاختبارات (`tests/test_structure_policy_constants.py`، `tests/test_update_preview_readonly.py`، `tests/test_social_contract.py`).
- إصلاح جوهري في `/wipe` يصحّح افتراض «إصلاح H28» الخاطئ: ديسكورد **لا** يحذف قنوات القسم عند حذف القسم نفسه (توثيق API الرسمي: "Deleting a category does not delete its child channels") — كان المسح يتخطى أي قناة قسمها اتحذف في نفس الجلسة اعتمادًا على حذف متتالٍ غير موجود، فيبقى قنوات يتيمة على السيرفر بعد كل مسح رغم نجاح 1,327 اختبارًا (الـmock الأصلي كان بلا أقسام أصلًا). الحذف الآن على مرحلتين: كل القنوات غير الأقسام تُحذف صراحةً واحدًا واحدًا أولًا (في أسوأ ترتيب payload أيضًا) ثم الأقسام نفسها، بلا أي تخطٍّ مبني على كاش؛ الثريدات النشطة تُجلب من API عبر `fetch_active_threads()` بدل الكاش الناقص (الثريدات الخاصة/المؤرشفة) مع إبقاء ثريد روم الإبقاء؛ ويبهوكسات روم الإبقاء تُحذف صراحةً مع بقية الويبهوكسات؛ ومسح الرتب صار صارمًا: كل رتبة تحت رتبة البوت تُحذف — بما فيها رتب صاحب الأمر والمالك و`OWNER_IDS` — وتُعاد بناؤها من `/setup`، بينما تبقى `@everyone` ورتب التكاملات (managed) وما فوق صلاحيات البوت (403 من API) كما هي. أُضيف `tests/test_wipe_category_children.py` (4 اختبارات انحدار تحاكي سلوك API الحقيقي) وحُدّثت اختبارات H28 القديمة التي كانت تثبّت السلوك الخاطئ.
- تنفيذ خطة هيكلة السيرفر المعتمدة (26 قناة) في `/setup` و`/update`: قسم AFK سفلي خاص (`🔇 ┇ AFK`) آخر الأقسام في السيرفر مربوط بـafk_channel؛ إلغاء الفويس الثابت الأربعة (general-voice/community-voice/gaming-lobby/staff-voice — الصوت صار عند الطلب من غرف الألعاب فقط) مع حذفها تلقائيًا من السيرفرات الحية في `/update`؛ دمج clan-chat في general-chat وgaming-clips في `media-hub` وترقية room-panel-legacy إلى `hangout-rooms` عبر `LEGACY_CHANNEL_RENAMES` بحارس دمج آمن يمنع إعادة التسمية لو القناة الهدف موجودة أصلًا؛ إعادة تسمية الرتب (نائب المؤسس، نخبة السيرفر، أسطورة الكلان، محترف 🎯، رتبة البوت ⚙️) بخريطة `LEGACY_ROLE_RENAMES` دون فقدان أعضاء، وإلغاء رتبة إنجليزي ورتب الألعاب العشرة في `/update`؛ رتبة البوت تحت المؤسس مباشرة هرميًا لكن مخفية (hoist=False) مثل رتبة البوتات؛ ومصيدة don't-type تظهر للقراءة فقط للجميع (تحذير بصري دائم) والكتابة للموثّقين فقط فيُصطادوا.

- إصلاحات الجولة الثانية لجرد المراجعة الداخلي (6 إصلاحات بأثر تشغيلي): مسار الشتائم يوثّق في السجل والتحذير والخاص فقط ما نجح فعلًا من المسح/الكتم بدل افتراض النجاح؛ مسار السبام المتكرر يوثّق فشل الحظر والكتم البديل المطبق (مع تصحيح للعضو بدل وعيد زائف بالحظر)؛ سجل صفقة المتجر يُعاد محاولة حفظه مرة قبل الإغلاق (مطابقة لمسار تذاكر الدعم)؛ إغلاق صفقة مكتملة يحفظ حالة `completed` النهائية بدل استبدالها بـ`closed` فتبقى أهلية تقييم البائع سارية؛ فشل حذف قناة الصفقة يطلق تحذيرًا ظاهرًا للإدارة في الخاص وسجل السيرفر بدل سطر كونسول؛ حذف الخدمة يفحص حجز صفقة قيد الإنشاء (`shop_service_attempts`) داخل نفس المعاملة بدل حذف خدمة أثناء إنشاء صفقة عليها؛ وفشل حذف رسالة بطاقة الخدمة يجرّد أزرارها بدل ترك بطاقة بأزرار ميتة. أُضيف `tests/test_report_remediations2.py` (12 اختبارًا).
- إصلاحات جرد المراجعة الداخلي (11 إصلاحًا بأثر تشغيلي): التذاكر تعيد محاولة حفظ الـtranscript مرة قبل حذف القناة؛ فتح صفقة المتجر يؤكد غياب القناة بـ`fetch_channel` (معيار H6) قبل إغلاق أي صفقة مفتوحة — النتيجة المجهولة تبقى مفتوحة وتُحسب ضمن الحد؛ فشل حفظ سجل الصفقة بعد إنشاء القناة يحذفها ويحرر حجز الخدمة بدل ترك قناة بلا سجل؛ سحب لعبة الروم يدمج الحقول المتغيرة على أحدث صف من القاعدة قبل الحفظ بدل كتابة نسخة قديمة فوق تعديل متوازٍ؛ تغيير وضع الروم أثناء كولداون التسمية يجدول تطبيق الاسم تلقائيًا بعد انتهاء النافذة؛ فشل نشر لوحة التحكم يعاد مرة واحدة؛ اعتماد الصانع يفرّق بين فشل ما قبل أي تعديل Discord (يرجع `❌` فيستعيد الطلب حالة `pending` ويكون إعادة المحاولة آمنة — منها رتبة الصانع الغائبة ومخطط phase15 المفقود) والنتيجة المجهولة (تبقى `⚠️` للمراجعة)؛ مزامنة قنوات الصانع تتحقق بـ`fetch_channel` قبل الإيقاف فتصلح المراجع المؤكدة الحذف بدل التوقف للأبد؛ إعلان البث الناجح الذي يفشل حفظ حالته يضع كولداون داخليًا يمنع تكرار الإعلان؛ جلب المحتوى الخارجي عبر مفتّح مقيّد (https بنفس المضيف، بحد 3 قفزات) بدل إعادة التوجيه الافتراضية؛ ومزامنة رتب السلّم لا تشطب رتبة أعلى من المستوى المحسوب بعد رفع الصعوبة (تُزال الرتب الأدنى من الهدف فقط). أُضيف `tests/test_report_remediations.py` (19 اختبارًا) وحُدّث اختبارات السلوك المتغير.
- إصلاح فشل النسخ المشفّر على الإنتاج: `db/backup.py` كان يمرر سقف القرص (`BACKUP_MAX_BYTES`، افتراضي 256MiB) على إنه سقف لقطة الذاكرة الصارم في وحدة التشفير (64MiB) فتُرفض كل نسخة مشفّرة خارج النطاق؛ الآن يُستخدم السقف الفعّال `min(max_bytes, _MAX_DB_SIZE)` مع اختبار انحدار للسقف القرصي الأعلى، والنسخة الفاشلة ظلت تتخطى نفسها بأمان دون تلف بيانات.
- نقل `cryptography==50.0.2` إلى متطلبات التشغيل الأساسية في `requirements.txt` بعد تفعيل النسخ المشفّر عبر `BACKUP_ENCRYPTION_KEY` في الإنتاج؛ النسخ اليومي المشفّر فشل سابقًا عند الإقلاع بسبب غياب الحزمة الاختيارية، وتخطّى نفسه بأمان دون تلف بيانات.
- إضافة اشتراك صريح لكل عضو/لعبة عبر `/content_interest` ورسائل Steam خاصة بعد اشتراك العضو بنفسه فقط؛ الأمر يدير الاشتراكات ولا يرسل بحد ذاته. الإرسال خلف `MEMBER_CONTENT_NOTIFICATIONS_ENABLED=0` افتراضيًا، بحدود معدل وإيصالات تمنع إعادة محاولة DM المجهول؛ عروض المتاجر الأخرى لا تُطابق تخمينيًا.
- إضافة migration مقترح phase19 لتفضيلات أعضاء المحتوى وإيصالات DM، وخدمة مستقلة مؤكدة في لوحة `/control`. اختبارات صناعية فقط؛ لم يُطبق migration أو يُرسل DM على Discord حي.
- إضافة لوحة مالك من ست صفحات بحالات الخدمات وإجراءات محدودة؛ التغييرات المعدِّلة في `/update` و`/setup` تتطلب معاينة قراءة فقط وتأكيدًا مرتبطًا بالطلب، مع إعادة فحص التفويض والحالة ومنع التنفيذ عند فشل الفحص أو تغيّر نتيجته. تبقى المعاينات جزئية ولا تُثبت حالة Discord الحية.
- إضافة حجز مشترك دائم للغرف عبر الأنواع وسجل نية حذف قابل للاستئناف للغرف الذكية؛ يتطلب حذف الغرفة تأكيدًا وتحققًا من اختفاء الموارد المسجلة، وتبقى مهام التنظيف التلقائي معطّلة افتراضيًا. أُزيل مساعد `_sr_delete` القديم غير المحروس بعد حصر استخدامه وعدم وجود مستهلك إنتاجي في المستودع.
- تحديث خطة تخطيط `General` و`Community` و`Gaming` ومدخل `game-rooms` الموحد؛ الاختبارات محلية فقط ولم يُشغّل `/setup` أو `/update` على Discord.
- إضافة مشغّل بدء تشغيل اختياري لـ17 ملف SQL (المراحل 1–9 و11–16 و18–19) مع سجل checksums ومعاملة مستقلة لكل ملف وفشل مغلق عند drift؛ `AUTO_MIGRATIONS_ENABLED=0` افتراضيًا، والقاعدة الموجودة تُنسخ وتُتحقق قبل bootstrap أو migration. لم يُرحّل أي ملف على قاعدة إنتاجية.
- إضافة سجل phase18 دائم لنوايا حذف temp-voice، لمنع إعادة محاولة Discord تلقائيًا عند نتيجة غامضة أو فشل SQLite بعد الحذف. التنظيف التلقائي ما زال معطّلًا.
- تحديث جرد migrations إلى 17 ملفًا و51 كائنًا مقترحًا، مع إصلاح README وأدلة التسليم والتشغيل؛ لا يوجد phase10 أو phase17.
- إضافة نسخ SQLite يومية محلية محدودة opt-in مع تدوير وحصة؛ AES-GCM عند ضبط مفتاح اختياري، وإلا فهي plaintext محلية فقط. لا رفع خارجي ولا استخدام للإنتاج معتمد؛ اختُبرت على قواعد صناعية مؤقتة فقط.
- فرض حدود إضافية على كاشات الحالة المؤقتة والأصول/الأفاتارات، وإغلاق صور Pillow و`discord.File` والمخازن في مسارات رسم/إرسال البطاقات والنصوص؛ إضافة سجل دوّار محدود مع fallback إلى console.
- إتاحة بوابتي أرشفة/تنظيف قنوات الستريمر كإعدادات بيئية افتراضيها متوقف، وتحديث وثائق المخاطر وStaging؛ لم تُفعّل أي بوابة تشغيل أو تُلمس موارد إنتاج.

- ربط نشر ومزامنة العروض وأخبار Steam بسجل outbox مع تفعيل صريح معطّل افتراضيًا، وحماية من إعادة إرسال النتائج المجهولة؛ تحقق محلي فقط والرسائل القديمة غير المسجلة تحتاج مراجعة.

- إعدادات المالك والسيرفر الأساسي من البيئة مع تحقق قبل الاتصال و`python-dotenv`؛ يلزم ضبط المتغيرات قبل التشغيل. `/receipts` خاص ومحدود ويقرأ الجداول المقترحة دون ترحيل تلقائي. التحقق محلي فقط.
- إضافة زر ملخص عضو خاص للطاقم في التذاكر الجديدة مع إعادة فحص صلاحية الدعم عند الضغط؛ لا يظهر تلقائيًا على الرسائل القديمة. نقل تنسيق BiDi وإزالة shim `features.py`؛ استخراج SQLite المتبقي مؤجل.

- نقل بوابة التفعيل والكابتشا وحارس أوامر السلاش إلى `cogs/verification.py` مع الحفاظ على زر التفعيل الدائم؛ اختبارات محلية ومحاكاة فقط.

- نقل السوق والصفقات وتقييمات البائعين إلى `cogs/shop.py` مع الحفاظ على معرفات الأزرار وحدود الصفقات وسلوك المراجعة السابق؛ اختبارات محلية فقط.

- نقل نظام التذاكر والصفقات وطلبات الستريمر إلى `cogs/tickets.py` مع الحفاظ على معرّفات الأزرار الدائمة وحراس المراجعة؛ التحقق محلي بمحاكاة فقط.

- بدء طبقة معاملات XP مشتركة واستخدامها داخل الهدايا؛ بقية مسارات XP لم تُوحّد بعد.

- نقل أمر معاينة الترحيب إلى Cog مستقل؛ لم تتغير هوية زر الترحيب الدائم. توحيد XP واستعادة حجز الغرفة ما زالا غير مكتملين.

- نقل تحويل `/gift` إلى معاملة SQLite وإيصال لكل تفاعل؛ يتطلب ترحيلًا يدويًا مقترحًا ويفشل مغلقًا عند غيابه، دون ضمان للرتب أو إعادة المحاولة بمعرّف جديد.
- إضافة مسار برمجي لمراجعة حجز غرفة، وفحص صلاحيات وجهة المحتوى، ومقارنة تنسيق SQL دون تعديل النصوص المقتبسة.
- إضافة aiohttp صراحةً وتنبيه واضح بشأن اختبارات الترحيل والعزل.

- تحسين تدقيق تضارب رسائل outbox ليشمل السيرفر كله، وإضافة تحرير يدوي برمجي مشروط فقط عند التأكد من عدم الإرسال؛ النشر غير موصول.
- إزالة علامات الاتجاه الآمنة من عناوين المحتوى مع استمرار رفض محارف التحكم الخطرة؛ اختبارات محلية فقط.

- إضافة دليل رئيسي يشرح الملفات والتشغيل والقيود وحالة الميزات دون نقل ملفات أو تغيير سلوك البوت.
- إضافة تذكير بالتوثيق في قالب طلبات الدمج.

## سابقًا | مدمج في main

- تحسين تقرير `/health` وقراءة ذاكرة النظام المتاحة، والتمييز بين المهام المعطلة والمتوقفة، وتقييد رسم البطاقات المتزامن. اختبارات محلية معزولة فقط؛ لا قياس أداء حي.
- إضافة تقارير ومعاينات للمخطط واللوحات والغرف والمحتوى، ونموذج منفصل تجريبي للنسخ المشفّر. بعض المسارات غير مكتملة أو معطلة؛ انظر [حالة التسليم](docs/DELIVERY_STATUS.md).
- إبقاء التحديث الداخلي والحذف التلقائي للغرف والنسخ القديم غير المشفّر معطلين للسلامة. دمج الكود لا يثبت نشره على الاستضافة.

### قيد التطوير — معاملات الخبرة
- `/daily` يسجل المكافأة والستريك والدرع في معاملة واحدة؛ خبرة الرسائل والفويس تستخدم مسارًا معاملاتيًا. بقية مسارات الخبرة واستعادة حجز الرومات لم تكتمل بعد؛ لا يُعد هذا ضمانًا لسلامة `/gift` مع كل المسارات القديمة.
- قيد التطوير: الترحيب والمهام ومشتريات الزينة تسجل الرصيد وحالتها معًا بمعاملة SQLite. مكافآت MVP الحالية دروع وGG وإطار، و`/salute` لا يمنح XP مباشرة. لا تزال سلامة كل المسارات وإعادة المحاولة قيد المراجعة.
- قيد التطوير: مكافأة التعريف وحالة الدعوة والمكافآت الخاصة بها تُحفظ في معاملات SQLite؛ تحديد الدعوة من Discord يظل احتماليًا، وأمان إعادة محاولة الشراء وتنسيق `/wipe` لم يكتمل.
- PR #62: إيصالات مشتريات الزينة وإيقاف تكرار التفاعلات السابقة للمسح لمسارات XP المحمية، مع ترحيل يدوي مقترح phase 7. الاعتماد على ساعة المضيف والعمليات القديمة وحدود ذرية Discord موضح في workboard.
- علامة `/wipe` تراعي توقيت الأمر والتأكيد من Discord بجانب ساعة المضيف، وترفض المسح عند غياب التوقيت؛ راجع قيود انحراف الساعة قبل النشر.

### قيد التطوير — فصل البروفايل ومراجعة حجوزات الرومات
- نُقل منطق البروفايل والترتيب الخاص إلى Cog باعتماديات محقونة، مع إبقاء تسجيل الأوامر والخدمات المشتركة.
- أُضيف حد أدنى لعمر حجز الغرفة قبل السماح باستعادة السجل؛ انتهاء المدة وحده لا يثبت انتهاء طلب Discord، وأمر الاستعادة الآمن لم يُوصل.
- أضيفت مهارة مراجعة مخطط SQLite وحالات الاستعادة.
- أداة `/game_room_recover` للطوارئ تستعيد فقط الحجز المحمي القديم الذي لم يبدأ إرساله، بعد فحص قنوات Discord حيًا وتأكيد الأدمن، مع تدقيق ذري. ترحيل phase 8 يدوي ووضع الحجز المحمي ما زال معطّلًا افتراضيًا؛ النتائج المجهولة لا تتحرر تلقائيًا.

### Panels and role selection

- Extracted panel views, role selection, synchronization, audit/recovery and gated publishing to `cogs/panels.py` with compatibility aliases and unchanged persistent IDs.
- Publishing new panels remains disabled by default; uncertain sends remain pending for manual review. Audit coverage is bounded, not a complete Discord inventory.

### Rooms and temporary voices

- Extracted smart rooms, temporary voices, game rooms, administration controls and guarded reservation/recovery workflows into `cogs/rooms.py`, retaining compatibility aliases and persistent component IDs.
- Automatic room cleanup, reservation-backed creation and backfill remain disabled by default; live Discord integration remains unverified.

### Streamers and content

- Extracted streamer polling, live notifications and audit to `cogs/streamers.py`, and content previews/settings and legacy free-game helpers to `cogs/content.py`, retaining compatibility aliases.
- Legacy free-game publication remains disabled; the tracked content edit primitive remains unwired. Streamer polling behavior is unchanged.

### Moderation and security

- Extracted moderation commands, warning/profanity handling, trap alerts, Anti-Nuke, raid/spam protection and lockdown into `cogs/moderation.py`, preserving compatibility aliases, runtime checks and persistent IDs.
- Existing Discord side effects, automatic lockdown release and partial-failure limitations remain; no live verification or deployment was performed.

### Community, invitations and welcome

- Extracted welcome greetings and cards, invite tracking and cards, suggestion views and quick guides into `cogs/community.py`, preserving component IDs and transactional XP integrations.
- Invite attribution and Discord/SQLite coordination remain subject to the existing visibility, concurrency and partial-failure limitations.

### Streamer registry SQLite extraction (PR #80)
- Moved dashboard account/theme reads and follower-role registration into an isolated SQLite store; reused the active-channel store. Role snapshot conflicts stop further synchronization, and theme updates do not recreate deleted accounts.
- Offline synthetic SQLite and mocked Discord tests only; Discord role creation and DB persistence remain non-atomic and may require manual review.

### MVP state transition SQLite extraction (PR #81)
- Moved seven conditional MVP transitions to an independent transactional store; stale resolution/recovery/completion stops processing.
- Expired or previously reopened ambiguous attempts no longer automatically resend after a missing bounded-history result; they remain for manual review. Old binaries can bypass this guard, and Discord and SQLite remain non-atomic.

### In-progress quick-level and help review (PR #82 draft)
- Read quick-level XP, rank and streak using a separate consistent SQLite snapshot; offer a verification-first help section for unverified members and correct misleading update guidance.
- This does not complete the requested SQLite extraction, server-permission audit, recovery workflows or lint cleanup; see the workboard before review or rollout.
- Draft follow-up: corrected the clan-chat setup comment, added static structure-policy checks and a private bounded read-only MVP review; automated safe settlement and comprehensive permission/order verification remain outstanding.
- Test imports now explicitly defer loading until after synthetic DB selection; default Ruff check is clean without E402 suppressions.
- Draft follow-up: include the free-games channel in separate-layout structure previews; document setup order and add design-level regression tests. Administrative settlement and full permission review remain incomplete.

### Owner control and news presentation (PR #83 draft)
- Added a private, owner/founder-authorized, read-only navigation view and a dated unverified-feed label for existing Steam news cards.
- Official free-to-keep sources and store verification, complete control/management workflows and broader news coverage remain unimplemented; no source was enabled and GamerPower is not yet replaced.
- Draft follow-up: owner control can explicitly select/unselect known games and toggle previously configured Steam news destinations; no automatic publication or global feature activation. Official free-to-keep replacement and the comprehensive dashboard remain incomplete.

### Epic promotion publisher (PR #83)
- The guarded publisher uses a separate `epic-free` source; old GamerPower settings are not migrated, and global autopublish remains disabled by default. Active Epic base-game offers with positive original and zero discounted price and a current promotion are filtered conservatively; the response does not prove permanent entitlement. Discord cards show the browser HTTPS link and a launcher URI for copying, not a clickable client link.

### PR #84 initial work (incomplete)
- Added independently opt-in Steam news for Call of Duty and GTA V Legacy; no member news preferences or full server-game coverage yet.
- Owner control can toggle an already-configured Epic source and privately review outbox and MVP counts; the requested full dashboard and Steam/GOG free-to-keep sources remain outstanding.
- PR #84 follow-up: adds a guild-bound, owner-confirmed fixperms entry point and a bounded numeric Steam News fetch helper. Dynamic game configuration, Steam/GOG offers and the comprehensive dashboard remain incomplete.
- PR #84 revised scope: dynamic guild Steam news games can be added disabled, enabled, disabled or removed from owner control; a manually reviewed phase11 schema is required. Guarded publication retains opt-in, outbox reservations and cross-source alias checks. Remaining Steam/GOG free offers, broader channel/room controls, SQLite work and phase10 settlement are deferred to #85.

### PR #85 accepted scope
- Added conservative opt-in Steam/GOG offer parsers and outbox publishing with bounded store fetches and honest current-discount cards. Schemas remain unverified against live store data; first-page discovery is not exhaustive.
- Extended the private channel/room tab with fixed content destination selection and a confirmed stored room name-pin setting. Remaining control tabs and fixperms button work are deferred to PR #86; live store-response verification is deferred to Staging.

### PR #87 — manual reconciliation proposal
- Adds an owner/founder-confirmed, evidence-referenced manual reconciliation workflow with transactional audit for MVP, content outbox and shop attempts. It never sends to Discord; an operator must independently verify evidence and quiesce workers.
- Adds manual phase13 schema proposal and readiness/rehearsal coverage; no migration is applied automatically. Remaining direct SQLite sites are deferred to PR #88.

### PR #88 — SQLite extraction batch
- Moves 38 of the 54 measured direct `bot.py` SQL lines, including atomic MVP run creation and snapshot-checked atomic streamer record removal, into scoped database modules. Sixteen measured lines remain, notably legacy streamer/invite writes interleaved with Discord; the textual metric excludes aliases and cogs.
- Disabled features remain disabled; cross-system operations remain non-atomic and require review on ambiguous outcomes.

### PR #89 — accepted limited scope
- Isolates legacy invite-card cleanup using durable pre-dispatch intents and snapshot-checked result recording; phase14 is a manual proposal. The cleanup remains disabled by default.
- Streamer SQLite/Discord paths remain unfinished; the 11 direct SQL sites and their external-effect boundaries are deferred to PR #90.

### PR #90 — streamer SQLite/Discord boundary
- Removes all 11 measured direct `_db` SQL sites from `bot.py` and moves streamer synchronization, retirement, cleanup, role registration and removal behind `db/streamer_hub_sync.py` snapshots, durable effect intents and `BEGIN IMMEDIATE` compare-and-set writes.
- Adds a manual-only phase15 proposal with permanent reserved/unknown fences. Ambiguous effects are not retried automatically; normal streamer mutations fail closed if the proposal is not installed. No migration or production/Discord operation was run; existing disabled cleanup flags remain off.
- Validation: network-isolated synthetic pytest **945 passed, 124 subtests**; Ruff and `git diff --check` passed.
