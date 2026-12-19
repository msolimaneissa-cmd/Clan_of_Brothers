//! HTML rendering for the admin panel: layout, escaping, tables, badges.
//!
//! Design language: Arabic RTL primary with English LTR secondary labels,
//! matching the bot's branded panel palette (`domain::catalog::colors`):
//! PRIMARY `#5865F2`, SUCCESS `#2ECC71`, WARNING `#F1C40F`, DANGER
//! `#E74C3C`, INFO `#00D4FF`. No external assets — inline CSS only.

use axum::response::Html;

use domain::catalog::{PANEL_SIGNATURE, SERVER_NAME_PLAIN};

/// HTML-escapes a value for safe interpolation into element text/attributes.
pub(super) fn escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#39;"),
            _ => out.push(ch),
        }
    }
    out
}

/// Truncates long text for table cells (appends an ellipsis when cut).
pub(super) fn trunc(s: &str, limit: usize) -> String {
    if s.chars().count() <= limit {
        s.to_string()
    } else {
        let cut: String = s.chars().take(limit).collect();
        format!("{cut}…")
    }
}

/// One table cell; `ltr` marks machine values (IDs, timestamps, keys).
pub(super) struct Cell {
    text: String,
    ltr: bool,
    pill: Option<&'static str>,
    raw: bool,
}

impl Cell {
    /// Arabic/free-text cell.
    pub fn t(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            ltr: false,
            pill: None,
            raw: false,
        }
    }

    /// Machine-value cell (rendered LTR monospace). Accepts any `Display`
    /// value (numbers, strings) to keep call sites terse.
    pub fn l(text: impl std::fmt::Display) -> Self {
        Self {
            text: text.to_string(),
            ltr: true,
            pill: None,
            raw: false,
        }
    }

    /// Status pill cell (colored badge).
    pub fn pill(text: impl Into<String>, class: &'static str) -> Self {
        Self {
            text: text.into(),
            ltr: false,
            pill: Some(class),
            raw: false,
        }
    }

    /// Pre-rendered HTML cell — ONLY for markup this module generated
    /// (action forms), never for database values.
    pub fn raw(html: String) -> Self {
        Self {
            text: html,
            ltr: false,
            pill: None,
            raw: true,
        }
    }

    pub(super) fn render(&self) -> String {
        if self.raw {
            return format!(r#"<td>{}</td>"#, self.text);
        }
        let esc = escape(&self.text);
        if let Some(cls) = self.pill {
            format!(r#"<td><span class="pill {cls}">{esc}</span></td>"#)
        } else if self.ltr {
            format!(r#"<td class="ltr">{esc}</td>"#)
        } else {
            format!(r#"<td>{esc}</td>"#)
        }
    }
}

/// Pill classes.
pub(super) const PILL_OK: &str = "p-ok";
pub(super) const PILL_WARN: &str = "p-warn";
pub(super) const PILL_BAD: &str = "p-bad";
pub(super) const PILL_INFO: &str = "p-info";
pub(super) const PILL_MUT: &str = "p-mut";

/// Navigation entry: route, Arabic label, English label.
pub(super) struct NavLink {
    pub href: &'static str,
    pub ar: &'static str,
    pub en: &'static str,
}

/// Full section list — every service the bot runs, one panel section each.
pub(super) const NAV: &[NavLink] = &[
    NavLink {
        href: "/",
        ar: "الرئيسية",
        en: "Overview",
    },
    NavLink {
        href: "/members",
        ar: "الأعضاء",
        en: "Members",
    },
    NavLink {
        href: "/moderation",
        ar: "الإشراف",
        en: "Moderation",
    },
    NavLink {
        href: "/tickets",
        ar: "التذاكر",
        en: "Tickets",
    },
    NavLink {
        href: "/economy",
        ar: "الاقتصاد",
        en: "Economy",
    },
    NavLink {
        href: "/social",
        ar: "الاجتماعي",
        en: "Social",
    },
    NavLink {
        href: "/rooms",
        ar: "الغرف",
        en: "Rooms",
    },
    NavLink {
        href: "/shop",
        ar: "المتجر",
        en: "Shop",
    },
    NavLink {
        href: "/content",
        ar: "المحتوى",
        en: "Content",
    },
    NavLink {
        href: "/community",
        ar: "المجتمع",
        en: "Community",
    },
    NavLink {
        href: "/streamers",
        ar: "المبدعين",
        en: "Streamers",
    },
    NavLink {
        href: "/system",
        ar: "النظام",
        en: "System",
    },
];

/// Formats a unix-seconds timestamp in the bot's Cairo timezone.
pub(super) fn fmt_time(unix: f64) -> String {
    if unix <= 0.0 {
        return "—".to_string();
    }
    match chrono::DateTime::from_timestamp(unix as i64, 0) {
        Some(dt) => dt
            .with_timezone(&chrono_tz::Africa::Cairo)
            .format("%Y-%m-%d %H:%M")
            .to_string(),
        None => "—".to_string(),
    }
}

/// Human duration like `5d 3h 2m` (rendered LTR).
pub(super) fn fmt_duration(secs: f64) -> String {
    let total = secs.max(0.0) as u64;
    let days = total / 86_400;
    let hours = (total % 86_400) / 3_600;
    let mins = (total % 3_600) / 60;
    if days > 0 {
        format!("{days}d {hours}h {mins}m")
    } else if hours > 0 {
        format!("{hours}h {mins}m")
    } else {
        format!("{mins}m")
    }
}

const CSS: &str = include_str!("panel.css");

/// Wraps section content in the full page shell (nav + header + footer).
pub(super) fn layout(
    title_ar: &str,
    title_en: &str,
    active: &str,
    csrf: &str,
    body: String,
) -> Html<String> {
    let nav: String = NAV
        .iter()
        .map(|l| {
            let cls = if l.href == active {
                " class=\"active\""
            } else {
                ""
            };
            format!(
                "<a href=\"{}\"{}>{}<small>{}</small></a>",
                l.href, cls, l.ar, l.en
            )
        })
        .collect();
    let html = format!(
        r#"<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{title_ar} — {SERVER_NAME_PLAIN}</title>
<style>{CSS}</style>
</head>
<body>
<header class="top">
  <div class="brand">
    <span class="logo">CB</span>
    <div>
      <h1>{SERVER_NAME_PLAIN}</h1>
      <span class="sub">لوحة تحكم المسؤول — Admin Control Panel</span>
    </div>
  </div>
  <form method="post" action="/logout" class="logout">
    <input type="hidden" name="csrf" value="{csrf}">
    <button type="submit">خروج / Logout</button>
  </form>
</header>
<nav>{nav}</nav>
<main>
  <div class="head"><h2>{title_ar}</h2><span class="en">{title_en}</span></div>
  {body}
</main>
<footer>{PANEL_SIGNATURE} <span dir="ltr">Clan of Brothers Web Panel</span></footer>
</body>
</html>"#
    );
    Html(html)
}

/// Renders the login page shell (no nav — pre-auth).
pub(super) fn login_page(error: Option<&str>) -> Html<String> {
    let err = match error {
        Some(msg) => format!(
            r#"<div class="login-err"><span class="pill p-bad">{}</span></div>"#,
            escape(msg)
        ),
        None => String::new(),
    };
    let html = format!(
        r#"<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>تسجيل الدخول — {SERVER_NAME_PLAIN}</title>
<style>{CSS}</style>
</head>
<body class="login-body">
<div class="login-card">
  <span class="logo">CB</span>
  <h1>{SERVER_NAME_PLAIN}</h1>
  <p class="sub">لوحة تحكم المسؤول — للدخول من فضلك أدخل مفتاح اللوحة</p>
  <p class="sub ltr-line">Owner control panel — enter the panel key</p>
  {err}
  <form method="post" action="/login">
    <input type="password" name="key" placeholder="مفتاح اللوحة / Panel key" autocomplete="off" required>
    <button type="submit">دخول / Sign in</button>
  </form>
</div>
<footer>{PANEL_SIGNATURE}</footer>
</body>
</html>"#
    );
    Html(html)
}

/// Info stat cards row.
pub(super) fn cards(items: &[(&str, String)]) -> String {
    let inner: String = items
        .iter()
        .map(|(t, n)| {
            format!(
                r#"<div class="card"><div class="n">{}</div><div class="t">{}</div></div>"#,
                escape(n),
                escape(t)
            )
        })
        .collect();
    format!(r#"<div class="cards">{inner}</div>"#)
}

/// A titled section box (card) wrapping tables or arbitrary HTML.
pub(super) fn section(title_ar: &str, title_en: &str, inner: String) -> String {
    format!(
        r#"<section class="box"><h3>{}<small>{}</small></h3>{inner}</section>"#,
        escape(title_ar),
        escape(title_en)
    )
}

/// A data table with Arabic headers; `rows` are prebuilt cell rows.
pub(super) fn table(headers: &[&str], rows: &[Vec<Cell>]) -> String {
    if rows.is_empty() {
        return r#"<div class="empty">لا توجد بيانات بعد — No records yet</div>"#.to_string();
    }
    let head: String = headers
        .iter()
        .map(|h| format!("<th>{}</th>", escape(h)))
        .collect();
    let body: String = rows
        .iter()
        .map(|cells| {
            let tds: String = cells.iter().map(Cell::render).collect();
            format!("<tr>{tds}</tr>")
        })
        .collect();
    format!("<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")
}

/// Success flash banner (after an action).
pub(super) fn flash_ok(msg: &str) -> String {
    format!(
        r#"<div class="flash-ok"><span class="pill {PILL_OK}">{}</span></div>"#,
        escape(msg)
    )
}

pub(super) fn action_form(
    action: &str,
    csrf: &str,
    hidden: &[(&str, String)],
    label: &str,
) -> String {
    let fields: String = hidden
        .iter()
        .map(|(k, v)| {
            format!(
                r#"<input type="hidden" name="{}" value="{}">"#,
                escape(k),
                escape(v)
            )
        })
        .collect();
    format!(
        r#"<form method="post" action="{action}" class="inline">{fields}<input type="hidden" name="csrf" value="{csrf}"><button type="submit" class="act">{}</button></form>"#,
        escape(label)
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn escape_covers_markup_characters() {
        assert_eq!(escape("a<b>&\"'"), "a&lt;b&gt;&amp;&quot;&#39;");
        assert_eq!(escape("نص عربي 123"), "نص عربي 123");
    }

    #[test]
    fn trunc_limits_and_marks_the_cut() {
        let long = "أ".repeat(300);
        let cut = trunc(&long, 120);
        assert!(cut.chars().count() == 121 && cut.ends_with('…'));
        assert_eq!(trunc("short", 120), "short");
    }

    #[test]
    fn duration_formatting_stays_compact() {
        assert_eq!(fmt_duration(0.0), "0m");
        assert_eq!(fmt_duration(125.0), "2m");
        assert_eq!(fmt_duration(3_600.0 * 5.0 + 120.0), "5h 2m");
        assert_eq!(fmt_duration(86_400.0 * 2.0 + 3_600.0), "2d 1h 0m");
    }

    #[test]
    fn time_formatting_handles_zero_and_valid_values() {
        assert_eq!(fmt_time(0.0), "—");
        assert_eq!(fmt_time(-5.0), "—");
        let t = fmt_time(0.0);
        let _ = t; // zero maps to the dash above
        let real = fmt_time(1_700_000_000.0);
        assert_eq!(real.len(), 16, "YYYY-MM-DD HH:MM shape: {real}");
        assert!(real.chars().nth(4) == Some('-'));
    }

    #[test]
    fn cells_render_ltr_pills_and_text() {
        let row = [Cell::l(12345), Cell::t("نص"), Cell::pill("مفتوح", PILL_OK)];
        let rendered = row.iter().map(Cell::render).collect::<String>();
        assert!(rendered.contains(r#"class="ltr""#));
        assert!(rendered.contains(r#"class="pill p-ok""#));
        assert!(rendered.contains("نص"));
    }

    #[test]
    fn empty_table_shows_the_bilingual_placeholder() {
        let out = table(&["عمود"], &[]);
        assert!(out.contains("لا توجد بيانات بعد"));
        assert!(out.contains("No records yet"));
    }
}
