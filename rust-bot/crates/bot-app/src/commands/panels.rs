//! panels domain — `/panel_publish` `/panel_audit` `/panel_recover`
//! `/text_catalog`, `build_panel_embed` for every panel key, and the
//! persistent panel components (rules_ack, nation/streamer selects, role
//! buttons, guide helpers, publish confirmation).

// ═══ MIGRATION CONTRACT (read me first) ═══
// SOURCE OF TRUTH: `cogs/panels.py` (+ `config.py` texts: rules/gate/trap/
// welcome, `panel_style.py` decoration, bot.py `_progression_thresholds_text`,
// and the sibling cogs' panel embeds). All Arabic copy below is verbatim.
// Contract: poise commands with `ctx: PoiseCtx<'_>`; helpers in crate::helpers;
// storage via state.db.with_tx/with_conn (`guild_cfg`, `panel_publish_attempts`
// — schema rust-bot/storage/baseline_schema.sql); constants in domain::catalog
// (panel_key/PANEL_PUBLISH_KEYS/panel_target_channel/cid/colors/chan).
//
// Documented deviations (v1):
//  1. `/panel_audit` audits the *recorded references* (`cfg[panels]` +
//     `roles_multi`) instead of a full channel-history duplicate scan; the
//     bounded REST budget class has no equivalent here. Read-only, honest.
//  2. `/panel_recover` previews the recorded reference + publish ledger and
//     never mutates: orphan adoption needs the full candidate scan — use
//     `/panel_publish` to re-create a lost panel.
//  3. `/panel_publish` key list matches the Python `_panel_publish_keys()` set
//     (15 keys; the `domain::catalog::PANEL_PUBLISH_KEYS` constant predates the
//     role keys — the local PUBLISH_KEYS below is the verbatim parity set).
//  4. `role_apply_streamer`/`role_apply_girls` redirect to the tickets panel:
//     the application modals are owned by tickets.rs (collector-based).
//  5. Panel GIF/image attachments and the `sel_follow_streamer` live snapshot
//     stay with the hosting `/update` flow (the select ships the Python
//     no-guild fallback option; the click re-reads the streamers table).
//  6. `sticky_*` text-catalog items are excluded (their builders live in the
//     community/social modules).
// HARD RULES: no unwrap/expect on runtime data; clippy clean; ephemeral
// default; Arabic verbatim; fail-closed on ambiguous state (never republish
// over an existing reference).

use std::collections::HashMap;
use std::sync::{Arc, LazyLock};

use parking_lot::Mutex;
use poise::serenity_prelude as serenity;
use rusqlite::params as sql_params;
use rusqlite::OptionalExtension;
use serenity::json::{json, Value as JsonValue};

use crate::commands::{shop, tickets};
use crate::error::BotError;
use crate::helpers::{self, PoiseCtx};
use crate::state::BotState;

use domain::catalog::{chan, cid, colors, panel_key};

/// International fallback role (`config.INTERNATIONAL_ROLE`).
const INTERNATIONAL: &str = "🌍 ┇ عالمي";

// ─────────────────────────── constants (parity) ───────────────────────────

/// Confirm button id of the publish flow (Rust v1 persistent id of
/// `PanelPublishConfirmView`, which used a transient view in Python).
const PUBLISH_YES: &str = "panel_publish_yes";
/// Streamer-follow select fallback value (Python `StreamerFollowSelect`).
const FOLLOW_NONE: &str = "__none__";

/// Publishable panel keys — verbatim parity of `_panel_publish_keys()`:
/// trap_warn + static specs (rules excluded) + guides + all three role keys.
const PUBLISH_KEYS: [&str; 15] = [
    panel_key::TRAP_WARN,
    panel_key::GATE,
    panel_key::INVITES_HUB,
    panel_key::TICKETS,
    panel_key::SHOP,
    panel_key::GAME_HUB,
    panel_key::SMART_HUB,
    panel_key::ADMIN_ROOMS,
    panel_key::WELCOME_CARD,
    panel_key::COMMANDS_GUIDE,
    panel_key::LEVELUP_GUIDE,
    panel_key::STAFF_OPS_GUIDE,
    panel_key::ROLES_COUNTRIES,
    panel_key::ROLES_RANKS,
    panel_key::ROLES_ALERTS,
];

/// Progression ladder for the gamer-toggle card (`config.LEVEL_ROLE_RULES`):
/// (minimum level, role name) — the role names `/setup` creates.
const PROGRESSION_RANKS: [(u64, &str); 5] = [
    (0, "🎮 ┇ لاعب"),
    (5, "⚡ ┇ متفاعل"),
    (10, "🎯 ┇ محترف"),
    (18, "🦁 ┇ من الإخوة"),
    (30, "🌟 ┇ أسطورة الكلان"),
];

/// Nation tip appended to every nation switch reply (`config.NATION_TIP_AR`).
const NATION_TIP: &str = "💬 تقدر تلاقي الجميع في قناة الشات العام.";
/// Welcome card body (`config.welcome_text`).
const WELCOME_MENTION: &str = "@everyone";

/// Pending publish confirmations per (guild, user) — bounded mirror of the
/// Python `PanelPublishConfirmView` single-use state.
/// Entry: (target channel id, panel key).
type PendingEntry = (u64, String);
static PENDING_PUBLISH: LazyLock<Mutex<HashMap<(u64, u64), PendingEntry>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

// ─────────────────────────── panel_style helpers ───────────────────────────

/// Unicode LTR isolate (mirror of the `domain::text` LRI constant).
const LRI: char = '\u{2066}';
/// Unicode pop directional isolate (mirror of the `domain::text` PDI constant).
const PDI: char = '\u{2069}';

/// Backtick-span-safe BiDi fix for panel prose.
///
/// `domain::text::find_ltr_runs` measures inline code spans by byte offset,
/// which panics when the code span carries multibyte content (e.g.
/// `` `🏠・غرف-التجمع` ``). This wrapper fixes the prose segments normally and
/// isolates the verbatim code segments with LRI…PDI — exactly what
/// `isolate_ltr_runs` would emit for an ASCII code span.
fn panel_text(text: &str) -> String {
    let parts: Vec<&str> = text.split('`').collect();
    // Balanced inline code: n backticks → n+1 (odd) segments; odd indices are code.
    if parts.len() >= 3 && parts.len() % 2 == 1 {
        // Balanced backticks: odd segments are verbatim inline code.
        let mut out = String::with_capacity(text.len() + parts.len() * 4);
        for (idx, seg) in parts.iter().enumerate() {
            if idx % 2 == 1 {
                out.push('`');
                if !seg.is_empty() {
                    out.push(LRI);
                    out.push_str(seg);
                    out.push(PDI);
                }
                out.push('`');
            } else {
                out.push_str(&domain::text::bidi_fix(seg, None));
            }
        }
        out
    } else {
        // Unbalanced or no backticks: the plain fix is safe (no code spans).
        domain::text::bidi_fix(text, None)
    }
}

/// Panel description body: code-span-safe fix, fitted to the Discord limit.
fn panel_body(body: &str) -> String {
    let fixed = panel_text(body);
    fixed.chars().take(4096).collect()
}

/// `panel_style.panel_rule(width)` — opening separator.
fn panel_rule(width: usize) -> String {
    "━".repeat(width.clamp(4, 64))
}

/// `panel_style.panel_section` — bold section header.
fn panel_section(title: &str) -> String {
    format!("▌ **{title}**")
}

/// `panel_style.panel_bullets` — one `◆` line per non-empty item.
fn panel_bullets(items: &[&str]) -> String {
    items
        .iter()
        .filter(|i| !i.trim().is_empty())
        .map(|i| format!("◆ {i}"))
        .collect::<Vec<_>>()
        .join("\n")
}

/// `panel_style.panel_steps` — numbered emoji steps up to 10.
fn panel_steps(items: &[&str]) -> String {
    const STEP: [&str; 10] = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"];
    let mut out = String::new();
    for (i, item) in items.iter().enumerate() {
        if item.trim().is_empty() {
            continue;
        }
        if !out.is_empty() {
            out.push('\n');
        }
        let marker = if i < STEP.len() {
            STEP[i]
        } else {
            &format!("{}.", i + 1)
        };
        out.push_str(marker);
        out.push(' ');
        out.push_str(item);
    }
    out
}

/// `panel_style.panel_badge` — status badge line.
fn panel_badge(state: &str, label: &str) -> String {
    let icon = match state {
        "ok" => "🟢",
        "wait" => "🟡",
        "off" => "🔴",
        _ => "⚪",
    };
    format!("{icon} **{label}**")
}

/// `panel_style.panel_footer` — guidance + creator signature (via helper).
fn panel_footer(embed: serenity::CreateEmbed, text: &str) -> serenity::CreateEmbed {
    helpers::embed_footer(embed, text)
}

// ─────────────────────────── verbatim text bodies ───────────────────────────

/// Rules content (`config.rules_text`) — 7 sections verbatim, Discord
/// markdown, 2000-char limit enforced by the fixed source text.
pub fn rules_text() -> String {
    let enforcement = [
        "التنبيه أولًا، ثم الكتم المتصاعد، وقد يصل إلى الحظر عند التكرار.",
        "الإداري يوثّق كل مخالفة في سجل الإدارة؛ القرار مبنى على دليل.",
        "لا تعترض على عقوبة في الشات العام — استخدم تذكرة استئناف من القانون 7.",
    ];
    let sections: [(&str, [&str; 4]); 7] = [
        (
            "1️⃣ الاحترام المتبادل",
            [
                "• يُمنع السبّ أو التنمّر أو الإساءة بسبب الدين أو الجنسية أو الشكل أو الصوت أو اللون.",
                "• الاختلاف مسموح؛ الإهانة غير مقبولة.",
                "• تتدرج العقوبة حسب الحالة من تنبيه إلى كتم، وقد تصل إلى الحظر.",
                "",
            ],
        ),
        (
            "2️⃣ الألفاظ واحترام الآخرين",
            [
                "• يحذف الفلتر الألفاظ المسيئة تلقائيًا. وقد يتبع ذلك تحذير أو إخراج من القناة الصوتية وكتم متصاعد.",
                "• عند تكرار المخالفة، قد تُسحب رتبة التفعيل ابتداءً من المخالفة رقم 4.",
                "",
                "",
            ],
        ),
        (
            "3️⃣ منع السبام والإعلانات",
            [
                "• يُمنع تكرار الرسائل أو نشر الإعلانات والدعوات دون إذن الإدارة.",
                "• تُحذف الروابط الاحتيالية ودعوات السيرفرات الأخرى، وقد تؤدي إلى الحظر.",
                "• قنوات الصور واللقطات مخصّصة للصور والفيديو فقط.",
                "",
            ],
        ),
        (
            "4️⃣ البيع والشراء الآمن",
            [
                "• نشر الخدمات متاح للأعضاء من المستوى 5 فأعلى، وبحد أقصى 3 خدمات لكل بائع.",
                "• استخدم تذكرة الصفقة لإتمام البيع أو الشراء بإشراف الإدارة.",
                "• الاحتيال يؤدي إلى حظر دائم. إساءة استخدام التذاكر قد تؤدي إلى كتم مؤقت.",
                "",
            ],
        ),
        (
            "5️⃣ قنوات الألعاب والصوت",
            [
                "• استخدم قنوات الألعاب لإنشاء روم صوتي أو للانضمام إلى روم مناسب.",
                "• يُمنع إزعاج الأعضاء أو تعطيل الرومات الصوتية.",
                "• قدّم أفكارك في قناة الاقتراحات؛ ستظهر للأعضاء للتصويت عليها.",
                "",
            ],
        ),
        (
            "6️⃣ الرتب والتدرّج",
            [
                "• تحصل على رتبة البداية بعد إتمام التحقق.",
                "• الترقيات التلقائية: متفاعل عند المستوى 5، محترف عند 10، أخ عند 18، وأسطورة عند 30.",
                "• التقديم على رتب صانع المحتوى والرتب الخاصة يكون عبر التذاكر، بعد مراجعة الإدارة.",
                "• رتب الإدارة يمنحها المؤسس حسب المسؤولية، ولا تُمنح بطلب مباشر.",
            ],
        ),
        (
            "7️⃣ الاستئناف والتواصل مع الإدارة",
            [
                "• إذا كنت تعترض على عقوبة، افتح تذكرة استئناف من قناة الدعم والتذاكر.",
                "• تُراجع الإدارة الاعتراض، ثم يكون قرارها نهائيًا. التزم بالاحترام أثناء الحوار.",
                "",
                "",
            ],
        ),
    ];
    let mut parts = vec![
        "# 📜 قوانين السيرفر".to_string(),
        "**أهلًا بك في بيت الإخوة**\nاقرأ القوانين قبل المشاركة — سطر واحد من الاحترام يغني عن مئة تنبيه.".to_string(),
        format!(
            "## عند المخالفة\n{}",
            enforcement.iter().map(|l| format!("◆ {l}")).collect::<Vec<_>>().join("\n")
        ),
    ];
    for (title, lines) in sections {
        let body = lines
            .iter()
            .filter(|l| !l.is_empty())
            .cloned()
            .collect::<Vec<_>>()
            .join("\n");
        parts.push(format!("## {title}\n{body}"));
    }
    domain::text::bidi_fix(&parts.join("\n\n"), None)
}

/// Welcome card body (`config.welcome_text("@everyone")`).
pub fn welcome_text(mention: &str) -> String {
    format!("🎉 أهلًا {mention} في بيت الإخوة!\nابدأ من قناة التفعيل، ثم اختر دولتك من قناة الرتب.")
}

/// Promotion ladder text (`bot._progression_thresholds_text`) — derived from
/// `config.LEVEL_PROGRESSION` with the verbatim Arabic pluralization.
pub fn progression_thresholds_text() -> String {
    let rows: [(u64, u64, u64, u64, &str); 4] = [
        (5, 3, 7, 5, "متفاعل"),
        (10, 8, 14, 10, "محترف"),
        (18, 15, 30, 15, "أخ"),
        (30, 25, 60, 25, "أسطورة"),
    ];
    rows.iter()
        .map(|(req, early, days, streak, label)| {
            let unit = if *days <= 10 { "أيام" } else { "يومًا" };
            format!("• {label}: المستوى {req}، أو L{early} مع استمرارية لمدة {days} {unit} في السيرفر أو ستريك {streak}.")
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// Gate panel body (`config.gate_embed` description).
fn gate_body() -> String {
    format!(
        "{}\nبوابة الدخول الوحيدة لقنوات البيت — تحقّق مرة واحدة ومباشرة تبدأ رحلتك.\n\n{}\n{}",
        panel_rule(24),
        panel_section("خطوات التفعيل"),
        panel_steps(&[
            "اضغط زر **تفعيل عضويتي** بالأسفل.",
            "أدخل الكود المكوّن من 5 حروف وأرقام الظاهر في الصورة.",
            "قنوات السيرفر تُفتح لك بعد نجاح التحقق.",
        ]),
    )
}

/// Trap panel body (`config.trap_warning_embed` description; 7-day timeout).
fn trap_body() -> String {
    format!(
        "{}\n{}\n\n{}\nدي فخ أمني لاكتشاف الحسابات المخترقة؛ أي عضو يكتب فيها يُكشف فورًا.\n\n{}\n{}",
        panel_rule(24),
        panel_badge("off", "قناة أمنية — الكتابة فيها تُكشف تلقائيًا"),
        panel_section("ليه القناة دي موجودة؟"),
        panel_section("اللي حاصل مع أي رسالة"),
        panel_bullets(&[
            "رسائل غير الإداريين تُحذف فورًا، ويُطبّق كتم لمدة 7 أيام.",
            "فتحتها بالخطأ؟ غادرها واستخدم قناة الشات العام.",
        ]),
    )
}

/// Roles panel #1 body (countries — `roles_panel_embeds()[0]`).
fn roles_countries_body() -> String {
    format!(
        "{}\n{}\n{}",
        panel_rule(20),
        panel_section("اختر دولتك"),
        panel_bullets(&[
            "اختر دولة عربية من القائمة الأولى.",
            "اختر دولة أخرى من القائمة الثانية، أو حدّد «دولي» إذا لم تجدها.",
        ]),
    )
}

/// Roles panel #2 body (ranks — `roles_panel_embeds()[1]`).
fn roles_ranks_body() -> String {
    format!(
        "{}\n{}\n{}\n\n{}\n{}",
        panel_rule(20),
        panel_section("الترقي التلقائي"),
        panel_bullets(&[
            "تبدأ بعد التحقق برتبة اللاعب.",
            &progression_thresholds_text()
        ]),
        panel_section("التقديم على الرتب الخاصة"),
        panel_bullets(&[
            "استخدم أزرار التقديم لصانع المحتوى أو الرتبة الخاصة.",
            "تراجع الإدارة الطلبات يدويًا؛ رتب الإدارة يمنحها المؤسس فقط.",
        ]),
    )
}

/// Roles panel #3 body (alerts — `roles_panel_embeds()[2]`).
fn roles_alerts_body() -> String {
    format!(
        "{}\n{}\n{}",
        panel_rule(20),
        panel_section("خصّص التنبيهات"),
        panel_bullets(&[
            "تابع صانع المحتوى المفضّل لتصلك إشعارات البث.",
            "استخدم الأزرار لتشغيل تنبيهات الأخبار أو العامة، واضغط مرة أخرى لإيقافها.",
        ]),
    )
}

/// Invites hub field pairs (`invite_hub_panel_embed`).
fn invites_hub_fields() -> Vec<(String, String)> {
    vec![
        (
            panel_section("مكافآت الدعوات"),
            panel_bullets(&[
                "**5 دعوات**  →  `+300 XP`",
                "**15 دعوة** →  `+900 XP`",
                "**30 دعوة** →  `+2,000 XP`",
            ]),
        ),
        (
            panel_section("احتساب عادل"),
            "الحسابات الأحدث من 3 أيام وإعادة الانضمام لا تُحتسب.".to_string(),
        ),
    ]
}

/// Game hub body (`rooms.game_hub_panel_embed`).
fn game_hub_body() -> String {
    format!(
        "{}\n🏠 ده البيت بتاع كل الروومات — كل حاجة تبدأ من هنا وبوابة إنشاء واحدة بس.\n\n{}\n{}\n\n{}\n{}\n\n{}\n{}\n\n{}",
        panel_rule(24),
        panel_section("إنشاء غرفة فريق"),
        panel_bullets(&[
            "اضغط «إنشاء غرفة فريق» تحت واختار اللعبة وحجم الفريق واسم القناة (اللعبة أو اسمك).",
            "لكل فريق قناة منفصلة حتى للعبة واحدة — والروم بتتولد بفويس + لوحة تحكم كاملة للمالك.",
            "لوحة المالك: قفل 🔒 • اسم ✏️ • حد أعضاء 👥 • طرد ⛔ • تسليم 👑 • حالة 💬 • حذف 🗑️.",
            "السعة تشمل المالك، وحدود كل الأوضاع ضمن حدود Discord.",
        ]),
        panel_section("أوضاع الروم"),
        panel_bullets(&[
            "🔔 **الدخول:** الروم المفتوحة ادخلها مباشرة من لستة الفويس؛ المقفولة اضغط «استئذان للدخول» والمالك يقبل من عنده.",
            "📣 **تجميع فريق:** كارت البحث عن فريق بيتحدث لوحده بالأعضاء والمقاعد الفاضية ويتقفل أول ما السكواد يتم.",
            "💬 **الشات:** الكتابة في شات الروم لأهل الروم بس — المقفولة أو الممتلئة تتحقق صلاحياتها تلقائيًا.",
        ]),
        panel_section("فروع أخرى"),
        panel_bullets(&[
            &format!("🏠 روومات التجمع والسينما → `{}`", chan::SMART_ROOM),
            &format!("🛠️ الإدارة تنشئ/تعدل/تحذف أي روم → `{}`", chan::ADMIN_ROOMS),
        ]),
        panel_badge("wait", "التنظيف التلقائي متوقف افتراضيًا للمراجعة الآمنة"),
    )
}

/// Smart (hangout) hub body (`rooms.hangout_hub_panel_embed`).
fn smart_hub_body() -> String {
    format!(
        "{}\nاضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\nمساحة القعدات والمشاهدات الجماعية.\n\n{}\n{}\n\n{}\n{}\n\n{}",
        panel_rule(24),
        panel_section("اختصارات الروم"),
        panel_steps(&[
            "**لوحة غرفتي** — افتح لوحة تحكم رومك فورًا: قفل 🔒 • اسم ✏️ • حد 👥 • طرد ⛔ • تسليم 👑 • حذف 🗑️.",
            "**إنشاء غرفة فريق** — مدخل الإنشاء الموحّد: لعبة + حجم + اسم.",
            "**غرفي النشطة** — قائمة روماتك الحية بالحالة والذروة.",
            "**إزاي بتشتغل؟** — دليل سريع للنظام كله.",
        ]),
        panel_section("أنواع الروومات"),
        panel_bullets(&[
            "💬 **تجمّع:** روم دردشة + فويس لأي قعدة مع الأصحاب.",
            "🎬 **سينما:** مشاهدة جماعية لبث أو فيلم — والكارت الحي بيتحدث بالأعضاء والذروة.",
            &format!("🛠️ **الإدارة (L3+):** تنشئ أو تعدل أو تحذف أي روم من `{}`.", chan::ADMIN_ROOMS),
            "⏳ **الروم الفاضية:** بتتنبه لمراجعة الحذف يدويًا — التنظيف التلقائي متوقف افتراضيًا للمراجعة الآمنة.",
        ]),
        panel_badge("wait", "الحذف التلقائي متوقف افتراضيًا — الروم الفاضية تُراجع يدويًا"),
    )
}

/// Admin rooms body (`rooms.admin_rooms_panel_embed`).
fn admin_rooms_body() -> String {
    format!(
        "{}\n{}\n{}\n\n{}\n-# ✦ للإدارة من المستوى الثالث فأعلى • تنسيق تلقائي لأسماء القنوات ونصوص ديسكورد",
        panel_rule(24),
        panel_section("تحكّم كامل في رومات السيرفر بضغطة زر"),
        panel_bullets(&[
            "➕ **إنشاء روم جديدة:** اختر القسم والنوع واللون، واكتب اسم الروم وتفاصيلها ومحتواها — والبوت يجمّل الاسم تلقائيًا (أول حرف كبير مضلّع + تنسيقات ديسكورد `###` • `**عريض**` • `>` • `-#`) ويثبّت اللوحة جواها!",
            "✏️ **تعديل روم / محتوى:** غيّر الاسم أو الوصف، انشر/حدّث رسالة منسّقة ومثبتة، أو اقفل/افتح الكتابة ووضع الصور والفيديو.",
            "🗑️ **حذف روم:** حذف آمن مع خطوة تأكيد وتسجيل فوري في سجل السيرفر.",
        ]),
        panel_badge("private", "اللوحة للإدارة من المستوى الثالث فأعلى فقط"),
    )
}

/// Commands guide body (`community._commands_guide_embed`).
fn commands_guide_body() -> String {
    format!(
        "{}\nاضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\nمركز التحكم الشخصي: كل اختصاراتك في مكان واحد.\n\n{}\n{}",
        panel_rule(24),
        panel_section("اختصاراتك اليومية"),
        panel_steps(&[
            "**أوامري** — دليل ذكي يعرض المتاح لرتبتك فقط.",
            "**بطاقتي** — بطاقة مستواك وبياناتك الشخصية.",
            "**مستواي الآن** — خبرتك وسلسلة حضورك في لحظة.",
            "**مهامي اليومية** — مهامك ومكافآتها.",
            "**ترتيبي الخاص** — موقعك في السيرفر.",
            "**المكافأة اليومية** — استلام متصاعد كل يوم.",
            "**دعوتي** — رابط دعوتك وإحصاءاتها لك وحدك.",
            "**نشاطات ولعب** — سجل اللعب والسهرات والتزكيات بأوامر جاهزة للضغط.",
        ]),
    )
}

/// Levelup guide body (`community._levelup_guide_embed`).
fn levelup_guide_body() -> String {
    format!(
        "{}\nاضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\nتدرّجك في البيت كله محسوب هنا.\n\n{}\n{}\n{}\n{}",
        panel_rule(24),
        panel_section("اختصارات الخبرة"),
        panel_steps(&[
            "**مستواي الآن** — خبرتك وسلسلة حضورك في لحظة.",
            "**ترتيبي الخاص** — موقعك في السيرفر (كل الأوقات/الشهر/الأسبوع).",
            "**بطاقتي** — بطاقة بياناتك الشخصية كاملة.",
            "**المكافأة اليومية** — استلام متصاعد يكبر كل يوم.",
            "**مهامي اليومية** — مهام سريعة بمكافآت XP.",
        ]),
        panel_section("إزاي تكسب خبرة؟"),
        panel_bullets(&[
            "تفاعل في القنوات، وشارك في الأنشطة، وكمّل مهامك اليومية.",
            &format!("سلّم الترقية:\n{}", progression_thresholds_text()),
        ]),
    )
}

/// Staff ops guide body (`community._staff_ops_guide_embed`).
fn staff_ops_guide_body() -> String {
    format!(
        "{}\nاضغط الأزرار تحت — كل نتيجة تظهر لك وحدك وتختفي تلقائيًا.\nغرفة عمليات البيت: كل عملية حساسة تُسجّل تلقائيًا.\n\n{}\n{}",
        panel_rule(24),
        panel_section("أدوات الإدارة"),
        panel_steps(&[
            "**أوامري الإدارية** — دليل أوامر رتبتك بالضبط.",
            "**الصلاحيات والحماية** — مصفوفة الحدود الأمنية والسلّم الإداري.",
            "**دليل الرتب** — تفصيل أوامر كل مستوى (L2 ← L5).",
            "**فحص الصحة** — الذاكرة والمهام وقاعدة البيانات والتحديث (L4+).",
            "**إعلان** — إعلان رسمي + إيفنت اختياري عبر مودال (L4+).",
            "**MVP** — معاينة نجم الأسبوع/الشهر قبل النشر (L4+).",
            "**وضع الطوارئ** — حالة القفل وتفعيل/إنهاء فوري (L4+).",
            "**أدوات المؤسس** — setup/panel_publish/fixperms/wipe (L5).",
        ]),
    )
}

// ─────────────────────────── component rows ───────────────────────────

fn button(id: &str, label: &str, style: serenity::ButtonStyle) -> serenity::CreateButton {
    serenity::CreateButton::new(id).label(label).style(style)
}

fn buttons_row(rows: Vec<serenity::CreateButton>) -> serenity::CreateActionRow {
    serenity::CreateActionRow::Buttons(rows)
}

fn select_row(menu: serenity::CreateSelectMenu) -> serenity::CreateActionRow {
    serenity::CreateActionRow::SelectMenu(menu)
}

fn string_menu(
    id: &str,
    placeholder: &str,
    options: Vec<serenity::CreateSelectMenuOption>,
) -> serenity::CreateSelectMenu {
    serenity::CreateSelectMenu::new(id, serenity::CreateSelectMenuKind::String { options })
        .placeholder(placeholder)
}

/// Rules acknowledge row (`RulesAckView`).
fn rules_ack_rows() -> Vec<serenity::CreateActionRow> {
    vec![buttons_row(vec![button(
        cid::RULES_ACK,
        "✅ فهمت القوانين",
        serenity::ButtonStyle::Success,
    )])]
}

/// Gate row (`GateView` verification button).
fn gate_rows() -> Vec<serenity::CreateActionRow> {
    vec![buttons_row(vec![button(
        cid::GATE_VERIFY,
        "✅ تفعيل عضويتي",
        serenity::ButtonStyle::Success,
    )])]
}

/// Invites hub rows (`InviteHubView` — 4 clean buttons).
fn invites_hub_rows() -> Vec<serenity::CreateActionRow> {
    vec![buttons_row(vec![
        button(
            cid::INV_HUB_MINE,
            "🎟️ بطاقة دعوتي",
            serenity::ButtonStyle::Success,
        ),
        button(
            cid::INV_HUB_COPY,
            "📋 انسخ بطاقتي",
            serenity::ButtonStyle::Primary,
        ),
        button(
            cid::INV_HUB_REFRESH,
            "🔄 حدّث رتبتي وعدّادي",
            serenity::ButtonStyle::Secondary,
        ),
        button(
            cid::INV_HUB_TOP,
            "🏆 ترتيبي",
            serenity::ButtonStyle::Secondary,
        ),
    ])]
}

/// Game hub rows (`GameHubPanelView`): create/autodetect/knock + mine/howto.
fn game_hub_rows() -> Vec<serenity::CreateActionRow> {
    vec![
        buttons_row(vec![
            button(
                cid::GHUB_CREATE,
                "🎮 إنشاء غرفة فريق",
                serenity::ButtonStyle::Success,
            ),
            button(
                cid::GHUB_AUTODETECT,
                "⚡ اكتشف اللعبة",
                serenity::ButtonStyle::Primary,
            ),
            button(
                cid::GHUB_KNOCK,
                "🔔 استئذان للدخول",
                serenity::ButtonStyle::Secondary,
            ),
        ]),
        buttons_row(vec![
            button(
                cid::GHUB_MY_ROOMS,
                "👥 غرفي النشطة",
                serenity::ButtonStyle::Secondary,
            ),
            button(
                cid::GHUB_HOWTO,
                "🧭 دليل الروومات",
                serenity::ButtonStyle::Secondary,
            ),
        ]),
    ]
}

/// Smart hub rows (`HangoutHubView`).
fn smart_hub_rows() -> Vec<serenity::CreateActionRow> {
    vec![buttons_row(vec![
        button(
            cid::HH_MY_PANEL,
            "👑 لوحة غرفتي",
            serenity::ButtonStyle::Primary,
        ),
        button(
            cid::HH_CREATE,
            "🎮 إنشاء غرفة فريق",
            serenity::ButtonStyle::Success,
        ),
        button(
            cid::HH_MY_ROOMS,
            "👥 غرفي النشطة",
            serenity::ButtonStyle::Secondary,
        ),
        button(
            cid::HH_HOWTO,
            "🧭 إزاي بتشتغل؟",
            serenity::ButtonStyle::Secondary,
        ),
    ])]
}

/// Admin rooms rows (`AdminRoomManagerView`).
fn admin_rooms_rows() -> Vec<serenity::CreateActionRow> {
    vec![
        buttons_row(vec![
            button(
                "arm_create",
                "➕ إنشاء روم جديدة",
                serenity::ButtonStyle::Success,
            ),
            button(
                "arm_edit",
                "✏️ تعديل روم / محتوى",
                serenity::ButtonStyle::Primary,
            ),
            button("arm_delete", "🗑️ حذف روم", serenity::ButtonStyle::Danger),
        ]),
        buttons_row(vec![button(
            "arm_report",
            "📊 تقرير الرومات",
            serenity::ButtonStyle::Secondary,
        )]),
    ]
}

/// Member quick guide rows (`MemberQuickGuideView`).
fn commands_guide_rows() -> Vec<serenity::CreateActionRow> {
    vec![
        buttons_row(vec![
            button(
                cid::MQG_RANK_HELP,
                "🧭 أوامري حسب رتبتي",
                serenity::ButtonStyle::Primary,
            ),
            button(
                cid::MQG_PROFILE,
                "🪪 بطاقتي",
                serenity::ButtonStyle::Success,
            ),
            button(
                cid::MQG_MY_LEVEL,
                "📈 مستواي الآن",
                serenity::ButtonStyle::Success,
            ),
            button(
                cid::MQG_QUESTS,
                "🎁 مهامي اليومية",
                serenity::ButtonStyle::Secondary,
            ),
            button(
                cid::MQG_TOP,
                "🏆 ترتيبي الخاص",
                serenity::ButtonStyle::Secondary,
            ),
        ]),
        buttons_row(vec![
            button(
                cid::MQG_DAILY,
                "🎁 المكافأة اليومية",
                serenity::ButtonStyle::Success,
            ),
            button(cid::MQG_INVITES, "🎟️ دعوتي", serenity::ButtonStyle::Primary),
            button(
                cid::MQG_ACTIVITIES,
                "🎯 نشاطات ولعب",
                serenity::ButtonStyle::Secondary,
            ),
        ]),
    ]
}

/// Levelup quick rows (`LevelUpQuickView`).
fn levelup_rows() -> Vec<serenity::CreateActionRow> {
    vec![
        buttons_row(vec![
            button(
                cid::LVL_MY_LEVEL,
                "📈 مستواي الآن",
                serenity::ButtonStyle::Success,
            ),
            button(
                cid::LVL_TOP,
                "🏆 ترتيبي الخاص",
                serenity::ButtonStyle::Secondary,
            ),
        ]),
        buttons_row(vec![
            button(
                cid::LVL_PROFILE,
                "🪪 بطاقتي",
                serenity::ButtonStyle::Primary,
            ),
            button(
                cid::LVL_DAILY,
                "🎁 المكافأة اليومية",
                serenity::ButtonStyle::Success,
            ),
            button(
                cid::LVL_QUESTS,
                "🎯 مهامي اليومية",
                serenity::ButtonStyle::Secondary,
            ),
        ]),
    ]
}

/// Staff ops rows (`StaffOpsGuideView`).
fn staff_ops_rows() -> Vec<serenity::CreateActionRow> {
    vec![
        buttons_row(vec![
            button(
                cid::OPS_MY_CMDS,
                "🧭 أوامري الإدارية",
                serenity::ButtonStyle::Primary,
            ),
            button(
                cid::OPS_MATRIX,
                "🛡️ الصلاحيات والحماية",
                serenity::ButtonStyle::Danger,
            ),
            button(
                cid::OPS_RANKS,
                "📋 دليل الرتب",
                serenity::ButtonStyle::Secondary,
            ),
        ]),
        buttons_row(vec![
            button(
                cid::OPS_HEALTH,
                "📊 فحص الصحة",
                serenity::ButtonStyle::Secondary,
            ),
            button(cid::OPS_ANNOUNCE, "📣 إعلان", serenity::ButtonStyle::Primary),
            button(
                cid::OPS_MVP,
                "⭐ نجم الفترة",
                serenity::ButtonStyle::Success,
            ),
        ]),
        buttons_row(vec![
            button(
                cid::OPS_RAIDMODE,
                "🚨 وضع الطوارئ",
                serenity::ButtonStyle::Danger,
            ),
            button(
                cid::OPS_OWNER,
                "👑 أدوات المؤسس",
                serenity::ButtonStyle::Secondary,
            ),
        ]),
    ]
}

/// Nation select options (`ArabNationSelect` / `ForeignNationSelect`).
/// Role values are the verbatim role names (flag emoji + space + country).
fn nation_menu(
    id: &str,
    names: &[&str],
    placeholder: &str,
    intl: bool,
) -> serenity::CreateSelectMenu {
    let mut options: Vec<serenity::CreateSelectMenuOption> = names
        .iter()
        .map(|name| serenity::CreateSelectMenuOption::new(*name, *name))
        .collect();
    if intl {
        options.push(
            serenity::CreateSelectMenuOption::new("دولي — دولتي غير موجودة", INTERNATIONAL)
                .description("لو دولتك مش في القائمة اختار «دولي»"),
        );
    }
    string_menu(id, placeholder, options)
}

/// Roles panel rows: countries (two selects), ranks (3 buttons), alerts
/// (follow select + 2 alert buttons).
fn roles_rows(key: &str) -> Vec<serenity::CreateActionRow> {
    match key {
        panel_key::ROLES_COUNTRIES => vec![
            select_row(nation_menu(
                cid::SEL_NATION_AR,
                &domain::catalog::NATION_ROLES_AR,
                "🏴 اختر دولتك العربية",
                false,
            )),
            select_row(nation_menu(
                cid::SEL_NATION_FR,
                &domain::catalog::NATION_ROLES_FR,
                "🌍 مش عربي؟ اختر دولتك",
                true,
            )),
        ],
        panel_key::ROLES_RANKS => vec![buttons_row(vec![
            button(
                cid::ROLE_GAMER_TOGGLE,
                "🎮 تحديث رتبة مستواي",
                serenity::ButtonStyle::Primary,
            ),
            button(
                cid::ROLE_APPLY_STREAMER,
                "📺 تقديم ستريمر",
                serenity::ButtonStyle::Secondary,
            ),
            button(
                cid::ROLE_APPLY_GIRLS,
                "🌸 تقديم رتبة بنات",
                serenity::ButtonStyle::Secondary,
            ),
        ])],
        _ => vec![
            select_row(string_menu(
                cid::SEL_FOLLOW_STREAMER,
                "📺 اتبع ستريمر",
                vec![
                    serenity::CreateSelectMenuOption::new("مفيش ستريمرز لسه", FOLLOW_NONE)
                        .description("القائمة تتحدث مع مزامنة اللوحات"),
                ],
            )),
            buttons_row(vec![
                button(
                    cid::ALERT_NEWS,
                    "📢 الأخبار",
                    serenity::ButtonStyle::Secondary,
                ),
                button(
                    cid::ALERT_PINGS,
                    "🔔 تنبيهات",
                    serenity::ButtonStyle::Secondary,
                ),
            ]),
        ],
    }
}

/// Publish-confirm action row (`PanelPublishConfirmView`).
fn publish_confirm_rows() -> Vec<serenity::CreateActionRow> {
    vec![buttons_row(vec![button(
        PUBLISH_YES,
        "نشر لوحة جديدة",
        serenity::ButtonStyle::Danger,
    )])]
}

// ─────────────────────────── panel builder ───────────────────────────

/// Builds the panel embed + component rows for a panel key. `None` for
/// unknown keys. Rules ship as an embed carrying `rules_text()` verbatim plus
/// the acknowledge button (the Python message-form rules stay with the
/// hosting `/setup` upsert).
pub async fn build_panel_embed(
    key: &str,
) -> Option<(serenity::CreateEmbed, Vec<serenity::CreateActionRow>)> {
    let embed = |title: &str, body: &str, color: u32| {
        helpers::styled_embed(title, color).description(panel_body(body))
    };
    let pair = |e: serenity::CreateEmbed, rows: Vec<serenity::CreateActionRow>| Some((e, rows));
    match key {
        panel_key::RULES => pair(
            embed("📜 قوانين السيرفر", &rules_text(), colors::WARNING),
            rules_ack_rows(),
        ),
        panel_key::GATE => pair(
            panel_footer(
                embed("🚪 تفعيل العضوية", &gate_body(), colors::SUCCESS),
                "تنبيه: الروابط الاحتيالية ودعوات السيرفرات الأخرى تُحذف تلقائيًا.",
            ),
            gate_rows(),
        ),
        panel_key::TICKETS => Some((tickets::ticket_panel_embed(), tickets::ticket_panel_rows())),
        panel_key::SHOP => Some((shop::shop_panel_embed(), shop::shop_panel_rows())),
        panel_key::INVITES_HUB => {
            let mut e = embed(
                "🎟️ بوابة الدعوات",
                &format!(
                    "{}\nأنشئ بطاقة دعوة مخصّصة لرتبتك. رابطك وصورتك وإحصاءاتك تظهر لك وحدك في رد خاص؛ الرابط الافتراضي دائم وبلا حد استخدامات.",
                    panel_rule(24)
                ),
                colors::INVITE,
            );
            for (name, value) in invites_hub_fields() {
                e = helpers::embed_field(e, &name, &value, false);
            }
            pair(
                panel_footer(e, "🎟️ اضغط «بطاقتي» للبدء"),
                invites_hub_rows(),
            )
        }
        panel_key::GAME_HUB => pair(
            panel_footer(
                embed("🎮 نظام الروومات الكامل", &game_hub_body(), colors::PRIMARY),
                "بوابة إنشاء واحدة • فرق منفصلة • لوحة واحدة للنظام كله",
            ),
            game_hub_rows(),
        ),
        panel_key::SMART_HUB => pair(
            panel_footer(
                embed(
                    "🏠 واجهة الروومات الترفيهية",
                    &smart_hub_body(),
                    colors::HANGOUT,
                ),
                "اضغط الأزرار تحت لاستخدام الواجهة",
            ),
            smart_hub_rows(),
        ),
        panel_key::ADMIN_ROOMS => pair(
            embed(
                "🛠️ لوحة إدارة الرومات",
                &admin_rooms_body(),
                colors::PRIMARY,
            ),
            admin_rooms_rows(),
        ),
        panel_key::WELCOME_CARD => pair(
            embed(
                "🎉 أهلًا بك في بيت الإخوة",
                &welcome_text(WELCOME_MENTION),
                colors::ORANGE,
            ),
            Vec::new(),
        ),
        panel_key::COMMANDS_GUIDE => pair(
            panel_footer(
                embed("⌨️ واجهة الأعضاء", &commands_guide_body(), colors::INFO),
                "اضغط الأزرار تحت لاستخدام الواجهة",
            ),
            commands_guide_rows(),
        ),
        panel_key::LEVELUP_GUIDE => pair(
            panel_footer(
                embed("⭐ واجهة المستويات", &levelup_guide_body(), colors::ORANGE),
                "اضغط الأزرار تحت لاستخدام الواجهة",
            ),
            levelup_rows(),
        ),
        panel_key::STAFF_OPS_GUIDE => pair(
            panel_footer(
                embed("🔐 واجهة الإدارة", &staff_ops_guide_body(), colors::WARNING),
                "كل عملية إدارية حساسة تُسجّل تلقائيًا",
            ),
            staff_ops_rows(),
        ),
        panel_key::TRAP_WARN => pair(
            panel_footer(
                embed(
                    "🚨 تنبيه أمني: ممنوع الكتابة في هذه القناة",
                    &trap_body(),
                    colors::DANGER,
                ),
                "هذه القناة مخصّصة للتنبيه الأمني.",
            ),
            Vec::new(),
        ),
        panel_key::ROLES_COUNTRIES => pair(
            embed("🌍 الدول والجنسيات", &roles_countries_body(), colors::ROLES),
            roles_rows(panel_key::ROLES_COUNTRIES),
        ),
        panel_key::ROLES_RANKS => pair(
            embed("🎮 الرتب والتقديمات", &roles_ranks_body(), colors::PRIMARY),
            roles_rows(panel_key::ROLES_RANKS),
        ),
        panel_key::ROLES_ALERTS => {
            let mut e = embed(
                "📺 المتابعة والتنبيهات",
                &roles_alerts_body(),
                colors::DANGER,
            );
            e = helpers::embed_footer(
                e,
                "قائمة الصنّاع لقطة من آخر مزامنة للوحات؛ الجديد يظهر بعد التحديث القادم.",
            );
            pair(e, roles_rows(panel_key::ROLES_ALERTS))
        }
        _ => None,
    }
}

// ─────────────────────────── choice parameters ───────────────────────────

/// `/panel_publish` / `/panel_recover` key choice (Python autocomplete values).
#[derive(Debug, poise::ChoiceParameter)]
pub enum PublishKeyChoice {
    #[name = "trap_warn"]
    TrapWarn,
    #[name = "gate"]
    Gate,
    #[name = "invites_hub"]
    InvitesHub,
    #[name = "tickets"]
    Tickets,
    #[name = "shop"]
    Shop,
    #[name = "game_hub"]
    GameHub,
    #[name = "smart_hub"]
    SmartHub,
    #[name = "admin_rooms"]
    AdminRooms,
    #[name = "welcome_card"]
    WelcomeCard,
    #[name = "commands_guide"]
    CommandsGuide,
    #[name = "levelup_guide"]
    LevelupGuide,
    #[name = "staff_ops_guide"]
    StaffOpsGuide,
    #[name = "roles_countries"]
    RolesCountries,
    #[name = "roles_ranks"]
    RolesRanks,
    #[name = "roles_alerts"]
    RolesAlerts,
}

impl PublishKeyChoice {
    /// Wire value (the panel key).
    fn value(&self) -> &'static str {
        match self {
            Self::TrapWarn => panel_key::TRAP_WARN,
            Self::Gate => panel_key::GATE,
            Self::InvitesHub => panel_key::INVITES_HUB,
            Self::Tickets => panel_key::TICKETS,
            Self::Shop => panel_key::SHOP,
            Self::GameHub => panel_key::GAME_HUB,
            Self::SmartHub => panel_key::SMART_HUB,
            Self::AdminRooms => panel_key::ADMIN_ROOMS,
            Self::WelcomeCard => panel_key::WELCOME_CARD,
            Self::CommandsGuide => panel_key::COMMANDS_GUIDE,
            Self::LevelupGuide => panel_key::LEVELUP_GUIDE,
            Self::StaffOpsGuide => panel_key::STAFF_OPS_GUIDE,
            Self::RolesCountries => panel_key::ROLES_COUNTRIES,
            Self::RolesRanks => panel_key::ROLES_RANKS,
            Self::RolesAlerts => panel_key::ROLES_ALERTS,
        }
    }
}

/// `/text_catalog` item choice (Python `_TEXT_CATALOG_CHOICES`, sticky items
/// excluded in v1 — see header deviation 6).
#[derive(Debug, poise::ChoiceParameter)]
pub enum PanelItemChoice {
    #[name = "القوانين"]
    Rules,
    #[name = "التفعيل"]
    Gate,
    #[name = "الدعوات"]
    InvitesHub,
    #[name = "التذاكر"]
    Tickets,
    #[name = "السوق"]
    Shop,
    #[name = "الألعاب"]
    GameHub,
    #[name = "رومات الإدارة"]
    AdminRooms,
    #[name = "الترحيب"]
    WelcomeCard,
    #[name = "دليل الأوامر"]
    CommandsGuide,
    #[name = "دليل الترقيات"]
    LevelupGuide,
    #[name = "دليل الإدارة"]
    StaffOpsGuide,
    #[name = "تحذير المصيدة"]
    TrapWarn,
    #[name = "الدول"]
    RolesCountries,
    #[name = "الرتب"]
    RolesRanks,
    #[name = "التنبيهات"]
    RolesAlerts,
}

impl PanelItemChoice {
    /// Wire value (the panel key).
    fn value(&self) -> &'static str {
        match self {
            Self::Rules => panel_key::RULES,
            Self::Gate => panel_key::GATE,
            Self::InvitesHub => panel_key::INVITES_HUB,
            Self::Tickets => panel_key::TICKETS,
            Self::Shop => panel_key::SHOP,
            Self::GameHub => panel_key::GAME_HUB,
            Self::AdminRooms => panel_key::ADMIN_ROOMS,
            Self::WelcomeCard => panel_key::WELCOME_CARD,
            Self::CommandsGuide => panel_key::COMMANDS_GUIDE,
            Self::LevelupGuide => panel_key::LEVELUP_GUIDE,
            Self::StaffOpsGuide => panel_key::STAFF_OPS_GUIDE,
            Self::TrapWarn => panel_key::TRAP_WARN,
            Self::RolesCountries => panel_key::ROLES_COUNTRIES,
            Self::RolesRanks => panel_key::ROLES_RANKS,
            Self::RolesAlerts => panel_key::ROLES_ALERTS,
        }
    }
}

// ─────────────────────────── storage helpers ───────────────────────────

/// Recorded reference of one panel (`cfg[panels][key]` or the roles_multi
/// slots): `(channel_id, message_id)`.
type PanelRef = (u64, u64);

/// Reads the recorded reference for a key (role keys read the multi slots).
fn read_reference(cfg: &JsonValue, key: &str) -> Option<PanelRef> {
    let panels = cfg.get("panels")?;
    if let Some(idx) = ["roles_countries", "roles_ranks", "roles_alerts"]
        .iter()
        .position(|k| *k == key)
    {
        let msgs = panels.get("roles_multi")?.as_array()?;
        let chans = panels
            .get("roles_multi_channels")
            .and_then(|c| c.as_array());
        let msg = msgs.get(idx)?.as_u64()?;
        if msg == 0 {
            return None;
        }
        let ch = chans
            .and_then(|c| c.get(idx))
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        return Some((ch, msg));
    }
    let entry = panels.get(key)?;
    let msg = entry.get("msg")?.as_u64()?;
    let ch = entry.get("ch").and_then(|v| v.as_u64()).unwrap_or(0);
    Some((ch, msg))
}

/// Publish-ledger row (`panel_publish_store.get_attempt`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AttemptRow {
    pub status: String,
    pub channel_id: i64,
    pub message_id: Option<i64>,
}

/// Reads the publish ledger row for one key.
fn read_attempt(
    state: &Arc<BotState>,
    gid: u64,
    key: &str,
) -> Result<Option<AttemptRow>, BotError> {
    state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT status, channel_id, message_id FROM panel_publish_attempts \
                 WHERE guild_id=?1 AND panel_key=?2",
                sql_params![gid as i64, key],
                |r| {
                    Ok(AttemptRow {
                        status: r.get(0)?,
                        channel_id: r.get(1)?,
                        message_id: r.get(2)?,
                    })
                },
            )
            .optional()?)
        })
        .map_err(helpers::storage_arabic)
}

/// Reserves a publish attempt (`panel_publish_store.reserve` parity: the
/// pending row survives crashes; no blind retry over an existing row).
fn reserve_attempt(
    state: &Arc<BotState>,
    gid: u64,
    key: &str,
    ch: u64,
    marker: &str,
) -> Result<(), BotError> {
    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "INSERT INTO panel_publish_attempts (guild_id, panel_key, channel_id, status, message_id, attempt_marker) \
                 VALUES (?1, ?2, ?3, 'pending', NULL, ?4) \
                 ON CONFLICT(guild_id, panel_key) DO UPDATE SET \
                 status='pending', channel_id=excluded.channel_id, message_id=NULL, \
                 attempt_marker=excluded.attempt_marker",
                sql_params![gid as i64, key, ch as i64, marker],
            )?;
            Ok(())
        })
        .map_err(helpers::storage_arabic)
}

/// Records the sent message id (`panel_publish_store.record_sent`).
fn record_sent(
    state: &Arc<BotState>,
    gid: u64,
    key: &str,
    ch: u64,
    msg: u64,
    marker: &str,
) -> Result<(), BotError> {
    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "UPDATE panel_publish_attempts SET status='recorded', message_id=?4, updated=updated \
                 WHERE guild_id=?1 AND panel_key=?2 AND attempt_marker=?3 AND channel_id=?5",
                sql_params![gid as i64, key, marker, msg as i64, ch as i64],
            )?;
            Ok(())
        })
        .map_err(helpers::storage_arabic)
}

/// Adopts the reference after the cfg write (`panel_publish_store.adopt`).
fn adopt_attempt(
    state: &Arc<BotState>,
    gid: u64,
    key: &str,
    ch: u64,
    msg: u64,
    marker: &str,
) -> Result<(), BotError> {
    state
        .db
        .with_tx(|tx| {
            tx.execute(
                "UPDATE panel_publish_attempts SET status='adopted', message_id=?4 \
                 WHERE guild_id=?1 AND panel_key=?2 AND attempt_marker=?3 AND channel_id=?5",
                sql_params![gid as i64, key, marker, msg as i64, ch as i64],
            )?;
            Ok(())
        })
        .map_err(helpers::storage_arabic)
}

/// Persists `cfg[panels][key] = {ch, msg, hash, img_sha}` atomically
/// (`cfg_update` read-modify-write parity).
fn persist_reference(
    state: &Arc<BotState>,
    gid: u64,
    key: &str,
    ch: u64,
    msg: u64,
) -> Result<(), BotError> {
    storage_sqlite::update_cfg(&state.db, gid, |doc| {
        if !doc.is_object() {
            *doc = json!({});
        }
        if !doc.get("panels").is_some_and(|v| v.is_object()) {
            doc["panels"] = json!({});
        }
        doc["panels"][key] = json!({"ch": ch, "msg": msg, "hash": "", "img_sha": ""});
    })
    .map_err(helpers::storage_arabic)?;
    Ok(())
}

/// 32-hex attempt marker (`secrets.token_hex(16)` parity).
fn attempt_marker() -> String {
    use rand::Rng;
    let mut rng = rand::rng();
    (0..32)
        .map(|_| format!("{:x}", rng.random_range(0u8..16)))
        .collect()
}

// ─────────────────────────── slash commands ───────────────────────────

/// Resolves the target channel by its canonical name from the cache.
fn target_channel(ctx: &PoiseCtx<'_>, key: &str) -> Option<serenity::ChannelId> {
    let name = domain::catalog::panel_target_channel(key)?;
    let gid = ctx.guild_id()?;
    ctx.cache().guild(gid).and_then(|g| {
        g.channels
            .iter()
            .find(|(_, ch)| ch.name == name)
            .map(|(id, _)| *id)
    })
}

/// ➕ نشر لوحة جديدة بعد معاينة وتأكيد منفصل
#[poise::command(slash_command, guild_only)]
async fn panel_publish(
    ctx: PoiseCtx<'_>,
    #[description = "مفتاح اللوحة — اضغط للقائمة"] key: PublishKeyChoice,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let key_v = key.value();
    let Some(channel) = target_channel(&ctx, key_v) else {
        return Err(BotError::arabic(
            "❌ قناة اللوحة غير موجودة — شغّل `/setup`.",
        ));
    };
    helpers::defer_ephemeral(&ctx).await?;
    // Fail-closed preflight: registered panel or unsettled attempt blocks a
    // second copy (parity of `_publish_new_panel` + `reserve`).
    let cfg = storage_sqlite::get_cfg(&state.db, gid).map_err(helpers::storage_arabic)?;
    if read_reference(&cfg, key_v).is_some() {
        helpers::reply_text(&ctx, "اللوحة مسجّلة؛ لا تنشر نسخة").await?;
        return Ok(());
    }
    if read_attempt(&state, gid, key_v)?.is_some() {
        helpers::reply_text(&ctx, "محاولة نشر سابقة غير محسومة؛ راجعها يدويًا").await?;
        return Ok(());
    }
    let Some((embed, _rows)) = build_panel_embed(key_v).await else {
        helpers::reply_text(
            &ctx,
            "❌ هذا المفتاح لا يدعم النشر اليدوي؛ استخدم مسار التحديث المسجّل.",
        )
        .await?;
        return Ok(());
    };
    {
        let mut pending = PENDING_PUBLISH.lock();
        if pending.len() > 256 {
            pending.clear();
        }
        pending.insert(
            (gid, ctx.author().id.get()),
            (channel.get(), key_v.to_string()),
        );
    }
    let content = format!(
        "🔎 `{key_v}`: المعاينة جاهزة ولم يُنشر شيء بعد.\nتأكيد منفصل ينشر لوحة جديدة؛ افحص القناة أولًا."
    );
    let reply = poise::CreateReply::default()
        .content(domain::text::bidi_fix(&content, None))
        .embed(embed)
        .components(publish_confirm_rows())
        .ephemeral(true);
    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    Ok(())
}

/// 🔎 فحص المراجع المسجّلة للوحات — قراءة فقط بدون تعديل أو حذف
#[poise::command(slash_command, guild_only)]
async fn panel_audit(ctx: PoiseCtx<'_>) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    helpers::defer_ephemeral(&ctx).await?;
    let cfg = storage_sqlite::get_cfg(&state.db, gid).map_err(helpers::storage_arabic)?;
    let current_user = ctx.cache().current_user().id;
    let mut refs: Vec<(String, PanelRef)> = Vec::new();
    if let Some(panels) = cfg.get("panels") {
        if let Some(map) = panels.as_object() {
            for (k, entry) in map {
                if k == "roles_multi"
                    || k == "roles_multi_channels"
                    || k == "roles_multi_hashes"
                    || k == "roles_multi_img_shas"
                    || k == "roles_img_sha"
                {
                    continue;
                }
                if let (Some(msg), Ok(m)) = (
                    entry.get("msg"),
                    entry.get("msg").and_then(|v| v.as_u64()).ok_or(()),
                ) {
                    let _ = msg;
                    let ch = entry.get("ch").and_then(|v| v.as_u64()).unwrap_or(0);
                    if m > 0 {
                        refs.push((k.clone(), (ch, m)));
                    }
                }
            }
        }
        if let Some(msgs) = panels.get("roles_multi").and_then(|v| v.as_array()) {
            let chans = panels
                .get("roles_multi_channels")
                .and_then(|v| v.as_array());
            for (idx, m) in msgs.iter().enumerate() {
                let Some(m) = m.as_u64() else { continue };
                if m == 0 {
                    continue;
                }
                let ch = chans
                    .and_then(|c| c.get(idx))
                    .and_then(|v| v.as_u64())
                    .unwrap_or(0);
                refs.push((format!("roles_slot_{}", idx + 1), (ch, m)));
            }
        }
    }
    let mut lines = vec![
        "🔎 **فحص المراجع المسجّلة — قراءة فقط بدون تعديل أو حذف**".to_string(),
        "الفحص يغطي المراجع المسجّلة في الإعدادات فقط — بدون مسح تاريخ القنوات.".to_string(),
    ];
    let mut healthy = 0usize;
    let mut broken = 0usize;
    for (key, (ch, msg)) in refs.iter().take(20) {
        let fetched = serenity::ChannelId::new(*ch)
            .message(&ctx.http(), serenity::MessageId::new(*msg))
            .await;
        let status = match fetched {
            Ok(m) if m.author.id == current_user => {
                healthy += 1;
                "✅ سليم"
            }
            Ok(_) => {
                broken += 1;
                "🚫 ليس للبوت"
            }
            Err(_) => {
                broken += 1;
                "⚠️ غير موجود"
            }
        };
        lines.push(format!("• `{key}` → <#{ch}>: {status} (`{msg}`)"));
    }
    let unregistered: Vec<&str> = PUBLISH_KEYS
        .iter()
        .copied()
        .filter(|k| read_reference(&cfg, k).is_none())
        .collect();
    if !unregistered.is_empty() {
        lines.push(format!("• غير منشور بعد: {}", unregistered.join(", ")));
    }
    lines.push(format!("الملخص: {healthy} سليم، {broken} يحتاج مراجعة."));
    lines.push("⚠️ لا حذف تلقائي؛ النسخ المكتشفة تحتاج مراجعة إدارية.".to_string());
    if refs.len() > 20 {
        lines.push("⚠️ باقي النتائج لم تُعرض لضيق المساحة.".to_string());
    }
    helpers::reply_text(&ctx, lines.join("\n")).await?;
    Ok(())
}

/// 🔎 معاينة مرجع اللوحة المسجّل — قراءة فقط بدون اعتماد
#[poise::command(slash_command, guild_only)]
async fn panel_recover(
    ctx: PoiseCtx<'_>,
    #[description = "مفتاح اللوحة — اضغط للقائمة"] key: PublishKeyChoice,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    let Some(guild_id) = ctx.guild_id() else {
        return Err(BotError::arabic(domain::catalog::msg::GUILD_ONLY));
    };
    let gid = guild_id.get();
    let key_v = key.value();
    helpers::defer_ephemeral(&ctx).await?;
    let cfg = storage_sqlite::get_cfg(&state.db, gid).map_err(helpers::storage_arabic)?;
    let mut lines = vec![format!(
        "🔎 `{key_v}`: مراجعة المرجع المسجّل — قراءة فقط، بدون تعديل."
    )];
    match read_reference(&cfg, key_v) {
        None => {
            lines.push("• المرجع غير مسجّل؛ استخدم `/panel_publish` للنشر الجديد.".to_string());
        }
        Some((ch, msg)) => {
            let current_user = ctx.cache().current_user().id;
            let fetched = serenity::ChannelId::new(ch)
                .message(&ctx.http(), serenity::MessageId::new(msg))
                .await;
            match fetched {
                Ok(m) if m.author.id == current_user => {
                    lines.push(format!(
                        "• ✅ المرجع سليم: <#{ch}> (`{msg}`) — لا يحتاج استرجاع."
                    ));
                }
                Ok(_) => {
                    lines.push("• 🚫 المرجع يشير إلى رسالة ليست للبوت؛ تُركت دون تعديل — يحتاج مراجعة إدارية.".to_string());
                }
                Err(_) => {
                    lines.push("• ⚠️ المرجع يشير إلى رسالة غير متاحة؛ لم يُعدّل أو يُحذف شيء — راجع القناة يدويًا.".to_string());
                }
            }
        }
    }
    match read_attempt(&state, gid, key_v)? {
        Some(row) => lines.push(format!(
            "• سجل النشر: {} (رسالة: {}).",
            row.status,
            row.message_id
                .map(|m| m.to_string())
                .unwrap_or_else(|| "—".to_string())
        )),
        None => lines.push("• سجل النشر: لا محاولات مسجّلة.".to_string()),
    }
    lines.push(
        "الاعتماد اليدوي للمرشّحات غير مفعّل في هذا الإصدار؛ النشر عبر `/panel_publish`.".to_string(),
    );
    helpers::reply_text(&ctx, lines.join("\n")).await?;
    Ok(())
}

/// 📖 عرض النصوص الحالية للّوحات والأشرطة — قراءة فقط
#[poise::command(slash_command, guild_only)]
async fn text_catalog(
    ctx: PoiseCtx<'_>,
    #[description = "النص المطلوب"] item: PanelItemChoice,
) -> Result<(), BotError> {
    let state = ctx.data().clone();
    helpers::require_level(&ctx, &state, 4).await?;
    helpers::defer_ephemeral(&ctx).await?;
    let key = item.value();
    if key == panel_key::RULES {
        // rules → canonical plain text (Python `_text_catalog_content`).
        helpers::reply_text(&ctx, rules_text()).await?;
        return Ok(());
    }
    let Some((embed, _rows)) = build_panel_embed(key).await else {
        helpers::reply_text(&ctx, "❌ النص مش موجود.").await?;
        return Ok(());
    };
    let reply = poise::CreateReply::default()
        .content("📖 معاينة النص الحالي فقط؛ لا تتضمن الأزرار أو الصور.")
        .embed(embed)
        .ephemeral(true);
    poise::send_reply(ctx, reply)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;
    let _ = &state;
    Ok(())
}

/// Registered slash commands of this domain.
pub fn commands() -> Vec<poise::Command<Arc<BotState>, BotError>> {
    vec![
        panel_publish(),
        panel_audit(),
        panel_recover(),
        text_catalog(),
    ]
}

// ─────────────────────────── component plumbing ───────────────────────────

/// Staff level for component interactions (mirror of helpers::staff_level).
fn component_level(ctx: &serenity::Context, state: &Arc<BotState>, gid: u64, uid: u64) -> u8 {
    if state.config.owner_ids().iter().any(|o| o.get() == uid) {
        return 5;
    }
    let Some(g) = ctx.cache.guild(serenity::GuildId::new(gid)) else {
        return 0;
    };
    if g.owner_id.get() == uid {
        return 5;
    }
    let member_roles: Vec<u64> = g
        .members
        .get(&serenity::UserId::new(uid))
        .map(|m| m.roles.iter().map(|r| r.get()).collect())
        .unwrap_or_default();
    let records = storage_sqlite::staff_roles(&state.db, gid).unwrap_or_default();
    let mut level = 0u8;
    for (name, lvl) in domain::catalog::STAFF_LEVELS {
        if let Some((_, rid)) = records.iter().find(|(rname, _)| rname == name) {
            if member_roles.contains(rid) && lvl > level {
                level = lvl;
            }
        }
    }
    level
}

/// Sends the ephemeral component reply (Arabic BiDi-normalized).
fn ephemeral_reply(text: &str) -> serenity::CreateInteractionResponse {
    serenity::CreateInteractionResponse::Message(
        serenity::CreateInteractionResponseMessage::new()
            .content(domain::text::bidi_fix(text, None))
            .ephemeral(true),
    )
}

/// Sends an ephemeral embed reply (no components).
async fn finish_embed(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
    embed: serenity::CreateEmbed,
) -> Result<(), BotError> {
    let response = serenity::CreateInteractionResponse::Message(
        serenity::CreateInteractionResponseMessage::new()
            .embed(embed)
            .ephemeral(true),
    );
    component
        .create_response(&ctx.http, response)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))
}

/// Sends the ephemeral component reply and swallows Discord failures.
async fn finish_ephemeral(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
    text: &str,
) -> Result<(), BotError> {
    component
        .create_response(&ctx.http, ephemeral_reply(text))
        .await
        .map_err(|e| BotError::Discord(e.to_string()))
}

/// Cached member of the component author (None = guild data unavailable).
fn cached_member(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
) -> Option<serenity::Member> {
    component
        .guild_id?
        .to_guild_cached(&ctx.cache)
        .and_then(|g| g.members.get(&component.user.id).cloned())
}

/// First selected value of a string select interaction.
fn select_value(component: &serenity::ComponentInteraction) -> Option<String> {
    match &component.data.kind {
        serenity::ComponentInteractionDataKind::StringSelect { values } => values.first().cloned(),
        _ => None,
    }
}

/// Publish confirmation (`panel_publish_yes`): same guild + same member + L4
/// gate, single use, then reserve → send → record → cfg reference → adopt.
async fn handle_publish_confirm(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let uid = component.user.id.get();
    if component_level(ctx, state, gid, uid) < 4 {
        return finish_ephemeral(ctx, component, "❌ صلاحيتك مش كفاية.").await;
    }
    let Some((ch, key)) = PENDING_PUBLISH.lock().remove(&(gid, uid)) else {
        return finish_ephemeral(ctx, component, "⚠️ التأكيد استُخدم.").await;
    };
    let Some((embed, rows)) = build_panel_embed(&key).await else {
        return finish_ephemeral(
            ctx,
            component,
            "❌ هذا المفتاح لا يدعم النشر اليدوي؛ استخدم مسار التحديث المسجّل.",
        )
        .await;
    };
    let marker = attempt_marker();
    if let Err(e) = reserve_attempt(state, gid, &key, ch, &marker) {
        tracing::error!("panel publish reserve failed: {e}");
        return finish_ephemeral(
            ctx,
            component,
            "❌ لم يكتمل النشر أو نتيجته مجهولة؛ راجع السجل قبل أي إعادة.",
        )
        .await;
    }
    let sent = serenity::ChannelId::new(ch)
        .send_message(
            &ctx.http,
            serenity::CreateMessage::new()
                .embed(embed)
                .components(rows)
                .allowed_mentions(serenity::CreateAllowedMentions::new()),
        )
        .await;
    let msg = match sent {
        Ok(m) => m.id.get(),
        Err(e) => {
            tracing::error!("panel publish send failed ({key}): {e} — ledger row stays pending");
            return finish_ephemeral(
                ctx,
                component,
                "❌ لم يكتمل النشر أو نتيجته مجهولة؛ راجع السجل قبل أي إعادة.",
            )
            .await;
        }
    };
    if let Err(e) = record_sent(state, gid, &key, ch, msg, &marker) {
        tracing::error!("panel publish record_sent failed: {e}");
        return finish_ephemeral(
            ctx,
            component,
            "❌ لم يكتمل النشر أو نتيجته مجهولة؛ راجع السجل قبل أي إعادة.",
        )
        .await;
    }
    if let Err(e) = persist_reference(state, gid, &key, ch, msg) {
        tracing::error!("panel publish cfg write failed: {e}");
        return finish_ephemeral(
            ctx,
            component,
            "❌ نُشرت اللوحة لكن تسجيل المرجع فشل؛ راجع السجل قبل أي إعادة.",
        )
        .await;
    }
    if let Err(e) = adopt_attempt(state, gid, &key, ch, msg, &marker) {
        tracing::error!("panel publish adopt failed: {e}");
    }
    finish_ephemeral(ctx, component, "✅ نُشرت اللوحة وسُجّل مرجعها.").await
}

/// Rules acknowledge (`rules_ack`): ephemeral next-step guidance.
async fn handle_rules_ack(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(guild_id) = component.guild_id else {
        return Ok(());
    };
    // Snapshot the two channel mentions before any await (guard is !Send).
    let mentions: Vec<String> = {
        let Some(g) = guild_id.to_guild_cached(&ctx.cache) else {
            return finish_ephemeral(ctx, component, "✅ **تمام! قريت القوانين وفهمتها.**").await;
        };
        let mention_of = |name: &str| {
            g.channels
                .iter()
                .find(|(_, ch)| ch.name == name)
                .map(|(id, _)| format!("<#{id}>"))
        };
        let mut m = Vec::new();
        if let Some(v) = mention_of(chan::VERIFY) {
            m.push(format!("👉 الخطوة الجاية: فعّل عضويتك من {v}."));
        }
        if let Some(c) = mention_of(chan::COMMANDS) {
            m.push(format!(
                "🧭 بعد التفعيل: كل أوامرك في {c} — والأزرار تنفّذ بدل الكتابة."
            ));
        }
        m
    };
    let mut parts = vec!["✅ **تمام! قريت القوانين وفهمتها.**".to_string()];
    parts.extend(mentions);
    finish_ephemeral(ctx, component, &parts.join("\n")).await
}

/// Nation select (both menus): exclusive role swap + verbatim reply.
async fn handle_nation_select(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let Some(chosen) = select_value(component) else {
        return Ok(());
    };
    let uid = component.user.id.get();
    let Some(member) = cached_member(ctx, component) else {
        return finish_ephemeral(ctx, component, "للسيرفرات فقط.").await;
    };
    // Snapshot every needed cache fact before any await (the guard is !Send).
    let snap = {
        let Some(g) = component
            .guild_id
            .and_then(|g| g.to_guild_cached(&ctx.cache))
        else {
            return finish_ephemeral(ctx, component, "للسيرفرات فقط.").await;
        };
        let mut nation_roles: Vec<&str> = domain::catalog::NATION_ROLES_AR.to_vec();
        nation_roles.extend(domain::catalog::NATION_ROLES_FR.iter());
        nation_roles.push(INTERNATIONAL);
        let added = g.role_by_name(&chosen).map(|r| r.id);
        let to_remove: Vec<(serenity::RoleId, String)> = nation_roles
            .iter()
            .filter(|name| **name != chosen)
            .filter_map(|name| g.role_by_name(name).map(|r| (r.id, r.name.clone())))
            .filter(|(role, _)| member.roles.contains(role))
            .collect();
        let has_added = added.is_some_and(|role| member.roles.contains(&role));
        (added, to_remove, has_added)
    };
    // Fail-closed: the chosen role must exist (parity of `/setup` gate).
    let Some(added) = snap.0 else {
        return finish_ephemeral(ctx, component, "⚠️ رتبة الجنسية مش موجودة — شغّل `/setup`").await;
    };
    let mut removed: Vec<String> = Vec::new();
    for (role, name) in snap.1 {
        if member.remove_role(&ctx.http, role).await.is_ok() {
            removed.push(name);
        } else {
            tracing::warn!("nation role removal failed (guild={gid}, member={uid})");
        }
    }
    let mut granted = true;
    if !snap.2 {
        granted = member.add_role(&ctx.http, added).await.is_ok();
    }
    if !granted {
        // L21: raw Discord errors stay in the log; users see the safe line.
        return finish_ephemeral(
            ctx,
            component,
            "❌ تعذّر تحديث الرتب — حاول تاني أو راجع السجل.",
        )
        .await;
    }
    let is_foreign = chosen == INTERNATIONAL
        || domain::catalog::NATION_ROLES_FR
            .iter()
            .any(|n| *n == chosen);
    let mut msg = if is_foreign {
        format!("🌍 Your country role is now: **{chosen}**")
    } else {
        format!("🌍 جنسيتك دلوقتي: **{chosen}**")
    };
    if !removed.is_empty() {
        if is_foreign {
            msg += &format!("\n🗑️ Removed previous: {}", removed.join(", "));
        } else {
            msg += &format!("\n🗑️ اتشالت: {}", removed.join(", "));
        }
    }
    msg += &format!("\n{NATION_TIP}");
    let _ = state;
    finish_ephemeral(ctx, component, &msg).await
}

/// Streamer follow select: unfollow/follow the recorded followers role.
async fn handle_follow_select(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let Some(chosen) = select_value(component) else {
        return Ok(());
    };
    if chosen == FOLLOW_NONE {
        return finish_ephemeral(ctx, component, "لسه مفيش ستريمرز — قدّم من 🎫 الدعم!").await;
    }
    let Ok(parsed) = chosen.parse::<u64>() else {
        // Stale option from an edited panel — answer honestly, never panic.
        return finish_ephemeral(
            ctx,
            component,
            "❌ قسم الستريمر ده مش موجود — جرّب تحدّث اللوحة.",
        )
        .await;
    };
    let role_id: Option<i64> = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT followers_role_id FROM streamers WHERE guild_id=?1 AND user_id=?2",
                sql_params![gid as i64, parsed as i64],
                |r| r.get(0),
            )
            .optional()?
            .flatten())
        })
        .unwrap_or(None);
    let Some(role_id) = role_id else {
        return finish_ephemeral(ctx, component, "❌ قسم الستريمر ده مش موجود.").await;
    };
    let role = serenity::RoleId::new(role_id as u64);
    let Some(member) = cached_member(ctx, component) else {
        return finish_ephemeral(ctx, component, "للسيرفرات فقط.").await;
    };
    // Resolve the role name before any await (cache guard is !Send).
    let role_name = component
        .guild_id
        .and_then(|g| g.to_guild_cached(&ctx.cache))
        .and_then(|g| g.roles.get(&role).map(|r| r.name.clone()))
        .unwrap_or_else(|| "المتابعين".to_string());
    let has_role = member.roles.contains(&role);
    if has_role {
        if member.remove_role(&ctx.http, role).await.is_err() {
            return finish_ephemeral(
                ctx,
                component,
                "❌ تعذّر تحديث الرتب — حاول تاني أو راجع السجل.",
            )
            .await;
        }
        return finish_ephemeral(
            ctx,
            component,
            &format!("➖ اتشيلت من متابعين **{role_name}**."),
        )
        .await;
    }
    if member.add_role(&ctx.http, role).await.is_err() {
        return finish_ephemeral(
            ctx,
            component,
            "❌ تعذّر تحديث الرتب — حاول تاني أو راجع السجل.",
        )
        .await;
    }
    finish_ephemeral(
        ctx,
        component,
        &format!("✅ اتبعت **{role_name}** — روح شوف قنواته!"),
    )
    .await
}

/// Alert role toggle (`alert_news` / `alert_pings`).
async fn handle_alert_toggle(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
    role_name: &str,
) -> Result<(), BotError> {
    let Some(member) = cached_member(ctx, component) else {
        return finish_ephemeral(ctx, component, "للسيرفرات فقط.").await;
    };
    // Snapshot role resolution + membership before awaits (guard is !Send).
    let role = {
        let Some(g) = component
            .guild_id
            .and_then(|g| g.to_guild_cached(&ctx.cache))
        else {
            return finish_ephemeral(ctx, component, "للسيرفرات فقط.").await;
        };
        g.role_by_name(role_name).map(|r| r.id)
    };
    let Some(role) = role else {
        return finish_ephemeral(ctx, component, "⚠️ الرتبة مش موجودة — شغّل `/setup`.").await;
    };
    let has_role = member.roles.contains(&role);
    if has_role {
        if member.remove_role(&ctx.http, role).await.is_err() {
            return finish_ephemeral(
                ctx,
                component,
                "❌ تعذّر تحديث الرتب — حاول تاني أو راجع السجل.",
            )
            .await;
        }
        return finish_ephemeral(
            ctx,
            component,
            &format!("➖ اتشالت منك رتبة **{role_name}** — مش هتنبّهولك تاني."),
        )
        .await;
    }
    if member.add_role(&ctx.http, role).await.is_err() {
        return finish_ephemeral(
            ctx,
            component,
            "❌ تعذّر تحديث الرتب — حاول تاني أو راجع السجل.",
        )
        .await;
    }
    finish_ephemeral(
        ctx,
        component,
        &format!("✅ اتبعتلك رتبة **{role_name}** — هننبهك فورًا!"),
    )
    .await
}

/// Gamer level toggle (`role_gamer_toggle`): level card + missing-role grant.
async fn handle_gamer_toggle(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let uid = component.user.id.get();
    let Some(member) = cached_member(ctx, component) else {
        return finish_ephemeral(ctx, component, "للسيرفرات فقط.").await;
    };
    let xp = storage_sqlite::xp_balance(&state.db, gid, uid).unwrap_or(0);
    let cur_lvl = domain::progression::level_for_total_xp(xp.max(0) as u64);
    let days_in = member
        .joined_at
        .map(|j| {
            (chrono::Utc::now().timestamp() - j.timestamp())
                .div_euclid(86_400)
                .max(0)
        })
        .unwrap_or(0);
    let streak_n: i64 = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT streak FROM daily_streak WHERE guild_id=?1 AND user_id=?2",
                sql_params![gid as i64, uid as i64],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
            .unwrap_or(0))
        })
        .unwrap_or(0);
    // Highest rank the level alone unlocks (`LEVEL_ROLE_RULES` parity).
    let tier_name = PROGRESSION_RANKS
        .iter()
        .filter(|(min, _)| cur_lvl >= *min)
        .map(|(_, name)| *name)
        .next_back()
        .unwrap_or(PROGRESSION_RANKS[0].1);
    // Grant the highest missing progression role (snapshot, then await).
    let grant_target = {
        let Some(g) = component
            .guild_id
            .and_then(|g| g.to_guild_cached(&ctx.cache))
        else {
            return finish_ephemeral(ctx, component, "للسيرفرات فقط.").await;
        };
        PROGRESSION_RANKS
            .iter()
            .rev()
            .filter(|(min, _)| cur_lvl >= *min)
            .find_map(|(_, name)| {
                g.role_by_name(name)
                    .map(|r| r.id)
                    .filter(|role| !member.roles.contains(role))
            })
    };
    let mut granted = false;
    if let Some(role) = grant_target {
        granted = member.add_role(&ctx.http, role).await.is_ok();
    }
    let status = if granted {
        "✅ تم تحديث رتبتك بنجاح!"
    } else {
        "✅ رتبتك محدّثة بالفعل بأعلى درجة مستحقة!"
    };
    let msg = format!(
        "🎮 **رتبتك الحالية في السلّم:** {tier_name}\n\
         > ⭐ مستواك: **المستوى {cur_lvl}** • 📅 استمراريتك: **`{days_in}` يوم** • 🔥 ستريك `/daily`: **`{streak_n}` يوم**\n\
         > {status}\n\
         -# رتبتك في السلّم: {tier_name} (المستوى {cur_lvl} • {days_in} يوم • ستريك {streak_n} يوم)"
    );
    finish_ephemeral(ctx, component, &msg).await
}

/// Guide helper card for mqg_/lvl_ level buttons.
async fn handle_quick_level(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let uid = component.user.id.get();
    let xp = storage_sqlite::xp_balance(&state.db, gid, uid).unwrap_or(0);
    let level = domain::progression::level_for_total_xp(xp.max(0) as u64);
    let rank = storage_sqlite::xp_rank(
        &state.db,
        gid,
        uid,
        storage_sqlite::LeaderboardPeriod::All,
        "all",
    )
    .unwrap_or(0);
    let streak: i64 = state
        .db
        .with_conn(|c| {
            Ok(c.query_row(
                "SELECT streak FROM daily_streak WHERE guild_id=?1 AND user_id=?2",
                sql_params![gid as i64, uid as i64],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
            .unwrap_or(0))
        })
        .unwrap_or(0);
    let embed = helpers::styled_embed("📈 مستواي الآن", colors::SUCCESS).description(domain::text::bidi_fix(
        &format!(
            "🔒 **هذه البيانات تخصك وحدك.**\n\n**الخبرة:** `{xp}` XP\n**مستواك الحالي:** `{level}`\n**ترتيبك في السيرفر:** `#{rank}`\n**ستريك `/daily`:** `{streak}` يوم"
        ),
        None,
    ));
    finish_embed(ctx, component, embed).await
}

/// Guide helper card for mqg_top / lvl_top (private all-time ranking).
async fn handle_quick_top(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let uid = component.user.id.get();
    let xp = storage_sqlite::xp_balance(&state.db, gid, uid).unwrap_or(0);
    let level = domain::progression::level_for_total_xp(xp.max(0) as u64);
    let rank = storage_sqlite::xp_rank(
        &state.db,
        gid,
        uid,
        storage_sqlite::LeaderboardPeriod::All,
        "all",
    )
    .unwrap_or(0);
    let embed = crate::commands::community::leaderboard_embed(
        "🏆 ترتيبي الخاص",
        "كل الأوقات",
        rank,
        "خبرتك",
        xp,
        level,
        colors::WARNING,
    );
    finish_embed(ctx, component, embed).await
}

/// Guide helper card for mqg_quests / lvl_quests (quests card without claim).
async fn handle_quick_quests(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let uid = component.user.id.get();
    let day = domain::text::now_cairo().format("%Y-%m-%d").to_string();
    let qs = storage_sqlite::quest_state(&state.db, gid, uid, &day).unwrap_or(
        storage_sqlite::QuestState {
            q1: false,
            q2: false,
            q3: false,
            bonus_claimed: false,
        },
    );
    let body =
        crate::commands::social::quests_embed_body(qs.q1, qs.q2, qs.q3, qs.bonus_claimed, "");
    let embed = helpers::styled_embed("📋 مهامك اليومية", colors::INFO)
        .description(domain::text::bidi_fit(&body, 4096));
    finish_embed(ctx, component, embed).await
}

/// Staff security matrix helper (verbatim `_staff_security_matrix_embed`).
async fn handle_ops_matrix(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let body = "\
**المؤسس — المستوى 5**\n\
صلاحيات المالك وأوامر الإعداد والصيانة الكاملة.\n\
`/setup` • `/wipe` • `/fixperms` (التحديث الذاتي معطّل للمراجعة)\n\n\
**الإدارة العليا — المستوى 4**\n\
أوامر الإدارة المسجّلة فقط؛ لا يمكن حذف السيرفر أو تعديل الرتب الأعلى.\n\
`/update` • `/announce` • `/ban` • `/raidmode` • `/mvp` • `/health`\n\n\
**المشرف — المستوى 3**\n\
إدارة يومية محدودة، مثل التحذير والكتم والطرد وإدارة رومات اللعب والستريمرز.\n\
`/kick` • `/mute` • `/warn` • `/clearwarn` • `/clear` • `/lock` • `/slowmode` • `/streamer-admin`\n\n\
**الدعم الفني — المستوى 2**\n\
مساعدة الأعضاء وإدارة التذاكر، دون صلاحية الحظر أو تعديل القنوات والرتب.\n\n\
**الحماية التلقائية**\n\
• تغييرات البنية: تنبيه عند 2 عمليات خلال 30 ثانية.\n\
• الطرد أو الحظر الجماعي: تنبيه عند 5 عمليات خلال 60 ثانية.\n\
• عند تجاوز الحد، تُسحب رتب الفاعل ويُطبّق كتم 7 أيام ويُنبّه المالك.";
    let embed = helpers::styled_embed("🛡️ صلاحيات الإدارة والحماية", colors::DANGER)
        .description(domain::text::bidi_fix(body, None));
    finish_embed(ctx, component, embed).await
}

/// Staff ranks guide helper (verbatim `ops_ranks` embed).
async fn handle_ops_ranks(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let body = "\
**🎧 الدعم الفني (L2):**\n\
`/warn` • `/warnings` • `/mute` • `/unmute` • `/lock` • `/unlock` • `/slowmode`\n\n\
**🛡️ المشرف (L3):**\n\
كل أوامر الدعم + `/clear` • `/clearwarn` • `/kick` • `/giverank` • `/takerank` • `/streamer-admin add/remove` • `/managerooms`\n\n\
**⚔️ رئيس الإدارة والنائب (L4):**\n\
كل أوامر المشرف + `/ban` • `/announce` • `/mvp` • `/raidmode` • `/update` • `/health` • `/testwelcome`\n\n\
**👑 المؤسس / المالك (L5):**\n\
كل الأوامر + `/setup` • `/wipe` • `/fixperms` (التحديث الذاتي معطّل للمراجعة)";
    let embed = helpers::styled_embed("📋 أوامر كل رتبة إدارية بالتفصيل", colors::WARNING)
        .description(domain::text::bidi_fix(body, None));
    finish_embed(ctx, component, embed).await
}

/// Owner tools helper (`ops_owner` with the `/{name}` fallback mentions).
async fn handle_ops_owner(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let body = "\
**اضغط اسم الأمر مباشرة لفتحه جاهزًا** — كل النتائج تظهر لك وحدك.\n\
`/setup` — بناء/فحص بنية السيرفر الكاملة (معاينة ثم تأكيد).\n\
`/update` — تحديثات البوت (استخدم `full_repair` بعد الإعداد).\n\
`/panel_publish` — نشر/اعتماد اللوحات الثابتة بعد الإعداد.\n\
`/panel_audit` — فحص سلامة كل اللوحات المنشورة.\n\
`/fixperms` — إصلاح صلاحيات القنوات والرتب.\n\
`/wipe` — مسح كامل (يتطلب تأكيد مزدوج).\n\n\
🔒 التحديث الذاتي معطّل للمراجعة • النسخ الاحتياطي على القرص معطّل (صفر قرص).";
    let embed = helpers::styled_embed("👑 أدوات المؤسس", colors::WARNING)
        .description(domain::text::bidi_fix(body, None));
    let embed = embed.footer(serenity::CreateEmbedFooter::new(
        "المستوى 5 فقط — يظهر لك وحدك",
    ));
    finish_embed(ctx, component, embed).await
}

/// Rooms list helper (ghub_my_rooms / hh_my_rooms): the member's live rooms.
async fn handle_my_rooms(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let uid = component.user.id.get();
    let rows: Vec<(i64, String, String)> = state
        .db
        .with_conn(|c| {
            let mut stmt = c.prepare(
                "SELECT channel_id, emoji, game FROM game_rooms \
                 WHERE guild_id=?1 AND owner_id=?2 ORDER BY created_at DESC LIMIT 10",
            )?;
            let rows = stmt
                .query_map(sql_params![gid as i64, uid as i64], |r| {
                    Ok((r.get(0)?, r.get(1)?, r.get(2)?))
                })?
                .filter_map(|r| r.ok())
                .collect();
            Ok(rows)
        })
        .unwrap_or_default();
    let text = if rows.is_empty() {
        "👥 لا توجد رومات نشطة لك الآن — أنشئ غرفة فريق من «🎮 إنشاء غرفة فريق».".to_string()
    } else {
        let lines: Vec<String> = rows
            .iter()
            .map(|(ch, emoji, game)| format!("• <#{ch}> — {emoji} **{game}**"))
            .collect();
        format!("👥 **غرفك النشطة:**\n{}", lines.join("\n"))
    };
    finish_ephemeral(ctx, component, &text).await
}

/// Rooms howto helper: the game hub guide embed as an ephemeral card.
async fn handle_rooms_howto(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some((embed, _)) = build_panel_embed(panel_key::GAME_HUB).await else {
        return finish_ephemeral(ctx, component, "⚠️ الدليل غير متاح الآن.").await;
    };
    finish_embed(ctx, component, embed).await
}

/// Admin rooms wizard redirect (L3 gate) — the wizard lives in /managerooms.
async fn handle_admin_rooms_redirect(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<(), BotError> {
    let Some(gid) = component.guild_id.map(|g| g.get()) else {
        return Ok(());
    };
    let uid = component.user.id.get();
    if component_level(ctx, state, gid, uid) < 3 {
        return finish_ephemeral(ctx, component, "❌ للإدارة فقط (مشرف فأعلى).").await;
    }
    finish_ephemeral(
        ctx,
        component,
        "🛠️ استخدم `/managerooms` — معالج إنشاء وتعديل وحذف الرومات وتنسيق محتواها.",
    )
    .await
}

/// Simple command redirect helpers used by the guide buttons.
async fn finish_redirect(
    ctx: &serenity::Context,
    component: &serenity::ComponentInteraction,
    text: &str,
) -> Result<(), BotError> {
    finish_ephemeral(ctx, component, text).await
}

/// Component dispatch — persistent panel ids (mirrors `register_persistent_views`).
pub async fn on_component(
    ctx: &serenity::Context,
    state: &Arc<BotState>,
    component: &serenity::ComponentInteraction,
) -> Result<bool, BotError> {
    let Some(_guild_id) = component.guild_id else {
        return Ok(false);
    };
    match component.data.custom_id.as_str() {
        PUBLISH_YES => {
            handle_publish_confirm(ctx, state, component).await?;
            Ok(true)
        }
        cid::RULES_ACK => {
            handle_rules_ack(ctx, component).await?;
            Ok(true)
        }
        cid::SEL_NATION_AR | cid::SEL_NATION_FR => {
            handle_nation_select(ctx, state, component).await?;
            Ok(true)
        }
        cid::SEL_FOLLOW_STREAMER => {
            handle_follow_select(ctx, state, component).await?;
            Ok(true)
        }
        cid::ALERT_NEWS => {
            handle_alert_toggle(ctx, component, domain::catalog::NEWS_ROLE).await?;
            Ok(true)
        }
        cid::ALERT_PINGS => {
            handle_alert_toggle(ctx, component, domain::catalog::PINGS_ROLE).await?;
            Ok(true)
        }
        cid::ROLE_GAMER_TOGGLE => {
            handle_gamer_toggle(ctx, state, component).await?;
            Ok(true)
        }
        cid::ROLE_APPLY_STREAMER => {
            finish_redirect(
                ctx,
                component,
                "📺 التقديم من لوحة التذاكر: افتح 🎫・تذاكر-الدعم واضغط زر «📺 تقديم ستريمر».",
            )
            .await?;
            Ok(true)
        }
        cid::ROLE_APPLY_GIRLS => {
            finish_redirect(
                ctx,
                component,
                "🌸 التقديم من لوحة التذاكر: افتح 🎫・تذاكر-الدعم واضغط زر «🌸 تقديم أميرات».",
            )
            .await?;
            Ok(true)
        }
        cid::MQG_RANK_HELP | cid::OPS_MY_CMDS => {
            let gid = component.guild_id.map(|g| g.get()).unwrap_or(0);
            let uid = component.user.id.get();
            if component.data.custom_id.as_str() == cid::OPS_MY_CMDS
                && component_level(ctx, state, gid, uid) < 2
            {
                finish_ephemeral(ctx, component, "❌ اللوحة دي لفريق الإدارة فقط.").await?;
                return Ok(true);
            }
            finish_redirect(
                ctx,
                component,
                "🧭 استخدم `/help` — يعرض فقط الأوامر المتاحة لرتبتك.",
            )
            .await?;
            Ok(true)
        }
        cid::MQG_PROFILE | cid::LVL_PROFILE => {
            finish_redirect(
                ctx,
                component,
                "🪪 استخدم `/profile` — بطاقتك الشخصية تظهر لك وحدك.",
            )
            .await?;
            Ok(true)
        }
        cid::MQG_MY_LEVEL | cid::LVL_MY_LEVEL => {
            handle_quick_level(ctx, state, component).await?;
            Ok(true)
        }
        cid::MQG_QUESTS | cid::LVL_QUESTS => {
            handle_quick_quests(ctx, state, component).await?;
            Ok(true)
        }
        cid::MQG_TOP | cid::LVL_TOP => {
            handle_quick_top(ctx, state, component).await?;
            Ok(true)
        }
        cid::MQG_DAILY | cid::LVL_DAILY => {
            finish_redirect(
                ctx,
                component,
                "🎁 استخدم `/daily` — المكافأة تزيد كل يوم متتالي.",
            )
            .await?;
            Ok(true)
        }
        cid::MQG_INVITES => {
            finish_redirect(
                ctx,
                component,
                "🎟️ استخدم `/invites` — بطاقتك وإحصاءاتها تظهر لك وحدك.",
            )
            .await?;
            Ok(true)
        }
        cid::MQG_ACTIVITIES => {
            finish_redirect(
                ctx,
                component,
                "🎯 **نشاطات ولعب — أوامر جاهزة:**\n\
                 `/squad` — سجل لعبك الصوتي الخاص.\n\
                 `/when` — انشر سهرة عامة (الأسماء مخفية).\n\
                 `/whenis` — حوّل وقت مصر لتوقيتك المحلي.\n\
                 `/salute` — تزكية شرف لزميل لعبت معه 15+ دقيقة.\n\
                 `/cosmetics` — إطارات الملف والألقاب وحرس الستريك.\n\
                 `/creators` — قنوات صنّاع المحتوى حسب المنصة.",
            )
            .await?;
            Ok(true)
        }
        cid::INV_HUB_MINE | cid::INV_HUB_COPY | cid::INV_HUB_REFRESH => {
            finish_redirect(
                ctx,
                component,
                "🎟️ استخدم `/invites` — بطاقتك وإحصاءاتها تظهر لك وحدك.",
            )
            .await?;
            Ok(true)
        }
        cid::INV_HUB_TOP => {
            handle_quick_top(ctx, state, component).await?;
            Ok(true)
        }
        cid::OPS_MATRIX => {
            let gid = component.guild_id.map(|g| g.get()).unwrap_or(0);
            let uid = component.user.id.get();
            if component_level(ctx, state, gid, uid) < 2 {
                finish_ephemeral(ctx, component, "❌ اللوحة دي لفريق الإدارة فقط.").await?;
                return Ok(true);
            }
            handle_ops_matrix(ctx, component).await?;
            Ok(true)
        }
        cid::OPS_RANKS => {
            let gid = component.guild_id.map(|g| g.get()).unwrap_or(0);
            let uid = component.user.id.get();
            if component_level(ctx, state, gid, uid) < 2 {
                finish_ephemeral(ctx, component, "❌ اللوحة دي لفريق الإدارة فقط.").await?;
                return Ok(true);
            }
            handle_ops_ranks(ctx, component).await?;
            Ok(true)
        }
        cid::OPS_HEALTH | cid::OPS_ANNOUNCE | cid::OPS_MVP | cid::OPS_RAIDMODE => {
            let gid = component.guild_id.map(|g| g.get()).unwrap_or(0);
            let uid = component.user.id.get();
            if component_level(ctx, state, gid, uid) < 4 {
                finish_ephemeral(ctx, component, "❌ الأدوات دي للإدارة العليا (L4+).").await?;
                return Ok(true);
            }
            let text = match component.data.custom_id.as_str() {
                cid::OPS_HEALTH => "📊 استخدم `/health` — الذاكرة والمهام وقاعدة البيانات.",
                cid::OPS_ANNOUNCE => "📣 استخدم `/announce` — إعلان رسمي للسيرفر.",
                cid::OPS_MVP => "⭐ استخدم `/mvp` — نجم الأسبوع أو الشهر.",
                _ => "🚨 استخدم `/raidmode` — تفعيل أو إنهاء وضع الطوارئ.",
            };
            finish_redirect(ctx, component, text).await?;
            Ok(true)
        }
        cid::OPS_OWNER => {
            let gid = component.guild_id.map(|g| g.get()).unwrap_or(0);
            let uid = component.user.id.get();
            if component_level(ctx, state, gid, uid) < 5 {
                finish_ephemeral(ctx, component, "❌ الأدوات دي للمؤسس/المالك فقط (L5).").await?;
                return Ok(true);
            }
            handle_ops_owner(ctx, component).await?;
            Ok(true)
        }
        cid::GHUB_MY_ROOMS | cid::HH_MY_ROOMS => {
            handle_my_rooms(ctx, state, component).await?;
            Ok(true)
        }
        cid::GHUB_HOWTO | cid::HH_HOWTO => {
            handle_rooms_howto(ctx, component).await?;
            Ok(true)
        }
        cid::GHUB_AUTODETECT => {
            finish_redirect(
                ctx,
                component,
                "⚡ اكتشاف اللعبة يعمل تلقائيًا عند دخول روم الفريق؛ لو ما اكتشفش، استخدم «إنشاء غرفة فريق».",
            )
            .await?;
            Ok(true)
        }
        cid::HH_MY_PANEL => {
            finish_redirect(
                ctx,
                component,
                "👑 افتح لوحة تحكم رومك من داخل الروم نفسها — الأزرار تحت لوحة الروم.",
            )
            .await?;
            Ok(true)
        }
        "arm_create" | "arm_edit" | "arm_delete" | "arm_report" => {
            handle_admin_rooms_redirect(ctx, state, component).await?;
            Ok(true)
        }
        _ => Ok(false),
    }
}

// ─────────────────────────── tests ───────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rules_text_has_seven_verbatim_sections() {
        let text = domain::text::strip_bidi_controls(&rules_text());
        assert!(text.contains("# 📜 قوانين السيرفر"));
        assert!(text.contains("**أهلًا بك في بيت الإخوة**"));
        assert!(text.contains("## عند المخالفة"));
        assert!(text.contains("## 1️⃣ الاحترام المتبادل"));
        assert!(text.contains("## 2️⃣ الألفاظ واحترام الآخرين"));
        assert!(text.contains("## 3️⃣ منع السبام والإعلانات"));
        assert!(text.contains("## 4️⃣ البيع والشراء الآمن"));
        assert!(text.contains("## 5️⃣ قنوات الألعاب والصوت"));
        assert!(text.contains("## 6️⃣ الرتب والتدرّج"));
        assert!(text.contains("## 7️⃣ الاستئناف والتواصل مع الإدارة"));
        assert!(text.contains("ابتداءً من المخالفة رقم 4"));
        assert!(text.contains("المستوى 5 فأعلى، وبحد أقصى 3 خدمات"));
        assert!(
            text.chars().count() <= 2000,
            "rules must fit one Discord message"
        );
    }

    #[test]
    fn code_spans_with_multibyte_content_survive_panel_text() {
        // Regression guard: `domain::text::find_ltr_runs` panics on code spans
        // carrying multibyte content (byte-indexed span); the wrapper must not.
        for (label, body) in [
            ("game_hub", game_hub_body()),
            ("smart_hub", smart_hub_body()),
            ("admin_rooms", admin_rooms_body()),
            ("gate", gate_body()),
            ("trap", trap_body()),
            ("roles_ranks", roles_ranks_body()),
            ("commands", commands_guide_body()),
            ("levelup", levelup_guide_body()),
            ("ops", staff_ops_guide_body()),
        ] {
            let fixed = panel_text(&body);
            // Directional marks added, visible content preserved verbatim.
            assert_eq!(
                domain::text::strip_bidi_controls(&fixed),
                domain::text::strip_bidi_controls(&body),
                "panel body drift in {label}"
            );
        }
        assert!(panel_text(&game_hub_body()).contains("🏠・غرف-التجمع"));
        assert!(panel_text(&smart_hub_body()).contains("🛠️・إدارة-الرومات"));
        assert!(panel_text(&admin_rooms_body()).contains("عريض"));
        let invites = panel_text("↔ `+300 XP` عادي");
        assert!(domain::text::strip_bidi_controls(&invites).contains("+300 XP"));
    }

    #[test]
    fn publish_keys_match_python_set() {
        let expected = [
            "trap_warn",
            "gate",
            "invites_hub",
            "tickets",
            "shop",
            "game_hub",
            "smart_hub",
            "admin_rooms",
            "welcome_card",
            "commands_guide",
            "levelup_guide",
            "staff_ops_guide",
            "roles_countries",
            "roles_ranks",
            "roles_alerts",
        ];
        assert_eq!(PUBLISH_KEYS.len(), 15);
        for key in PUBLISH_KEYS {
            assert!(expected.contains(&key), "unexpected publish key {key}");
            assert!(
                domain::catalog::panel_target_channel(key).is_some(),
                "publish key {key} lacks a target channel"
            );
        }
        let mut sorted = PUBLISH_KEYS.to_vec();
        sorted.sort_unstable();
        sorted.dedup();
        assert_eq!(sorted.len(), PUBLISH_KEYS.len(), "duplicate publish key");
    }

    #[test]
    fn progression_thresholds_match_python_lines() {
        let text = progression_thresholds_text();
        assert!(text.contains(
            "• متفاعل: المستوى 5، أو L3 مع استمرارية لمدة 7 أيام في السيرفر أو ستريك 5."
        ));
        assert!(text.contains(
            "• محترف: المستوى 10، أو L8 مع استمرارية لمدة 14 يومًا في السيرفر أو ستريك 10."
        ));
        assert!(text.contains(
            "• أخ: المستوى 18، أو L15 مع استمرارية لمدة 30 يومًا في السيرفر أو ستريك 15."
        ));
        assert!(text.contains(
            "• أسطورة: المستوى 30، أو L25 مع استمرارية لمدة 60 يومًا في السيرفر أو ستريك 25."
        ));
    }

    #[test]
    fn welcome_text_is_verbatim() {
        assert_eq!(
            welcome_text("@everyone"),
            "🎉 أهلًا @everyone في بيت الإخوة!\nابدأ من قناة التفعيل، ثم اختر دولتك من قناة الرتب."
        );
    }

    #[test]
    fn panel_bodies_keep_verbatim_lines() {
        assert!(gate_body().contains("اضغط زر **تفعيل عضويتي** بالأسفل."));
        assert!(gate_body().contains("▌ **خطوات التفعيل**"));
        assert!(trap_body().contains("🚨") || trap_body().contains("🔴"));
        assert!(trap_body().contains("دي فخ أمني لاكتشاف الحسابات المخترقة"));
        assert!(trap_body().contains("ويُطبّق كتم لمدة 7 أيام"));
        assert!(roles_countries_body().contains("اختر دولة عربية من القائمة الأولى."));
        assert!(roles_ranks_body().contains("• متفاعل: المستوى 5"));
        assert!(roles_alerts_body().contains("تابع صانع المحتوى المفضّل لتصلك إشعارات البث."));
        assert!(game_hub_body().contains("بوابة إنشاء واحدة بس"));
        assert!(smart_hub_body().contains("مساحة القعدات والمشاهدات الجماعية."));
        assert!(admin_rooms_body().contains("تحكّم كامل في رومات السيرفر بضغطة زر"));
        assert!(commands_guide_body().contains("مركز التحكم الشخصي"));
        assert!(levelup_guide_body().contains("تدرّجك في البيت كله محسوب هنا."));
        assert!(staff_ops_guide_body().contains("غرفة عمليات البيت"));
    }

    #[test]
    fn invites_hub_fields_are_verbatim() {
        let fields = invites_hub_fields();
        assert_eq!(fields.len(), 2);
        assert!(fields[0].0.contains("مكافآت الدعوات"));
        assert!(fields[0].1.contains("**5 دعوات**  →  `+300 XP`"));
        assert!(fields[0].1.contains("**30 دعوة** →  `+2,000 XP`"));
        assert!(fields[1]
            .1
            .contains("الحسابات الأحدث من 3 أيام وإعادة الانضمام لا تُحتسب."));
    }

    #[test]
    fn role_keys_map_to_multi_slots() {
        // role keys read roles_multi[i] in reference order.
        let cfg = json!({"panels": {
            "roles_multi": [11, 22, 33],
            "roles_multi_channels": [1, 2, 3],
            "gate": {"ch": 5, "msg": 6}
        }});
        assert_eq!(
            read_reference(&cfg, panel_key::ROLES_COUNTRIES),
            Some((1, 11))
        );
        assert_eq!(read_reference(&cfg, panel_key::ROLES_RANKS), Some((2, 22)));
        assert_eq!(read_reference(&cfg, panel_key::ROLES_ALERTS), Some((3, 33)));
        assert_eq!(read_reference(&cfg, panel_key::GATE), Some((5, 6)));
        assert_eq!(read_reference(&cfg, panel_key::TRAP_WARN), None);
        // zero slot = unregistered
        let zero = json!({"panels": {"roles_multi": [0, 0, 0], "roles_multi_channels": []}});
        assert_eq!(read_reference(&zero, panel_key::ROLES_RANKS), None);
    }

    #[test]
    fn choice_values_are_the_python_ones() {
        assert_eq!(PublishKeyChoice::Gate.value(), "gate");
        assert_eq!(PublishKeyChoice::RolesRanks.value(), "roles_ranks");
        assert_eq!(PublishKeyChoice::TrapWarn.value(), "trap_warn");
        assert_eq!(PanelItemChoice::Rules.value(), "rules");
        assert_eq!(PanelItemChoice::StaffOpsGuide.value(), "staff_ops_guide");
    }

    #[test]
    fn attempt_marker_is_32_hex_chars() {
        let m = attempt_marker();
        assert_eq!(m.len(), 32);
        assert!(m.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(attempt_marker(), attempt_marker(), "markers should differ");
    }

    #[test]
    fn pending_publish_is_single_use() {
        let map = Mutex::new(HashMap::new());
        map.lock().insert((1, 2), (3, "gate".to_string()));
        assert_eq!(map.lock().remove(&(1, 2)), Some((3, "gate".to_string())));
        assert_eq!(
            map.lock().remove(&(1, 2)),
            None,
            "second confirm must not pass"
        );
    }

    #[test]
    fn component_ids_are_the_registry_ones() {
        assert_eq!(cid::RULES_ACK, "rules_ack");
        assert_eq!(cid::SEL_NATION_AR, "sel_nation_ar");
        assert_eq!(cid::SEL_NATION_FR, "sel_nation_fr");
        assert_eq!(cid::SEL_FOLLOW_STREAMER, "sel_follow_streamer");
        assert_eq!(cid::ROLE_GAMER_TOGGLE, "role_gamer_toggle");
        assert_eq!(cid::ROLE_APPLY_STREAMER, "role_apply_streamer");
        assert_eq!(cid::ROLE_APPLY_GIRLS, "role_apply_girls");
        assert_eq!(cid::ALERT_NEWS, "alert_news");
        assert_eq!(cid::ALERT_PINGS, "alert_pings");
        assert_eq!(cid::GATE_VERIFY, "gate_verify");
        assert_eq!(cid::MQG_RANK_HELP, "mqg_rank_help");
        assert_eq!(cid::LVL_MY_LEVEL, "lvl_my_level");
        assert_eq!(cid::OPS_MATRIX, "ops_matrix");
        assert_eq!(cid::OPS_OWNER, "ops_owner");
        assert_eq!(cid::INV_HUB_MINE, "inv_hub_mine");
        assert_eq!(PUBLISH_YES, "panel_publish_yes");
    }

    #[test]
    fn progression_rank_names_are_setup_names() {
        assert_eq!(PROGRESSION_RANKS[0], (0, "🎮 ┇ لاعب"));
        assert_eq!(PROGRESSION_RANKS[4], (30, "🌟 ┇ أسطورة الكلان"));
        let tier = |lvl: u64| {
            PROGRESSION_RANKS
                .iter()
                .filter(|(min, _)| lvl >= *min)
                .map(|(_, n)| *n)
                .next_back()
                .unwrap_or("🎮 ┇ لاعب")
        };
        assert_eq!(tier(0), "🎮 ┇ لاعب");
        assert_eq!(tier(6), "⚡ ┇ متفاعل");
        assert_eq!(tier(30), "🌟 ┇ أسطورة الكلان");
    }

    #[tokio::test]
    async fn build_panel_embed_covers_every_publish_key() {
        for key in PUBLISH_KEYS {
            let built = build_panel_embed(key).await;
            assert!(built.is_some(), "publish key {key} has no panel builder");
            let (_, rows) = built.unwrap();
            for row in &rows {
                match row {
                    serenity::CreateActionRow::Buttons(bs) => {
                        assert!(!bs.is_empty() && bs.len() <= 5, "row overflow in {key}");
                    }
                    serenity::CreateActionRow::SelectMenu(_) => {}
                    _ => {}
                }
            }
        }
        for key in [
            panel_key::RULES,
            panel_key::ROLES_COUNTRIES,
            panel_key::ROLES_ALERTS,
        ] {
            assert!(build_panel_embed(key).await.is_some(), "{key} must build");
        }
        assert!(build_panel_embed("unknown_key").await.is_none());
    }
}
