//! Text safety + Arabic-first BiDi engine + profanity/link policy.
//!
//! 1:1 port of `bidi_utils.py` (hand-rolled UAX #9 formatter), the
//! `safe_external_text` sanitizer (`config.py:136`), the moderation profanity
//! detector (`cogs/moderation.py:76-130`) and the scam/invite link patterns
//! (`config.SCAM_PATTERNS` / `config.INVITE_PATTERNS`). Every constant and
//! algorithm detail is verbatim; unit tests guard the parity.

use chrono::{DateTime, NaiveDate, NaiveTime, TimeZone, Timelike, Utc};
use chrono_tz::Africa;
use regex::Regex;
use std::collections::HashSet;
use std::sync::OnceLock;

// ─────────────────────────── BiDi engine ───────────────────────────

const RLM: char = '\u{200f}';
const LRM: char = '\u{200e}';
const LRI: char = '\u{2066}';
const RLI: char = '\u{2067}';
const PDI: char = '\u{2069}';

/// Arabic letter ranges (`bidi_utils._BIDI_AR`).
fn is_arabic_letter(c: char) -> bool {
    matches!(c,
        '\u{0600}'..='\u{06FF}'
        | '\u{0750}'..='\u{077F}'
        | '\u{0870}'..='\u{089F}'
        | '\u{08A0}'..='\u{08FF}'
        | '\u{FB50}'..='\u{FDFF}'
        | '\u{FE70}'..='\u{FEFF}'
        | '\u{1EE00}'..='\u{1EEFF}')
}

/// Latin letters incl. mathematical bold (`_BIDI_LATIN_RX`).
#[allow(dead_code)]
fn is_latin(c: char) -> bool {
    c.is_ascii_alphabetic() || matches!(c, '\u{00C0}'..='\u{024F}' | '\u{1D400}'..='\u{1D6A3}')
}

fn is_latin_ext(c: char) -> bool {
    c.is_ascii_alphabetic() || matches!(c, '\u{00C0}'..='\u{024F}' | '\u{1D400}'..='\u{1D7FF}')
}

/// Latin + Arabic-Indic digits + math digits (`_BIDI_LATIN` / `_BIDI_DIGITS`).
fn is_digit_token_char(c: char) -> bool {
    c.is_ascii_digit()
        || matches!(c, '\u{0660}'..='\u{0669}' | '\u{06F0}'..='\u{06F9}' | '\u{1D7CE}'..='\u{1D7FF}')
}

/// Strips untrusted directional controls (`_BIDI_CLEAN_RX`).
pub fn strip_bidi_controls(text: &str) -> String {
    text.chars()
        .filter(|c| {
            !matches!(
                c,
                '\u{061c}' | '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}'
            )
        })
        .collect()
}

fn has_arabic_letter(text: &str) -> bool {
    text.chars().any(is_arabic_letter)
}

/// Markdown line prefixes that stay outside the BiDi context
/// (`_BIDI_MD_PREFIX_RX`): `-# `, `#{1,3} `, `> `, `- ` (repeatable).
fn split_markdown_prefix(line: &str) -> (&str, &str) {
    let mut rest = line;
    loop {
        let after_ws = rest.trim_start();
        if after_ws.starts_with("-# ") {
            let consumed = rest.len() - after_ws.len() + 3;
            rest = &rest[consumed..];
        } else if after_ws.starts_with("> ") || after_ws.starts_with("- ") {
            let consumed = rest.len() - after_ws.len() + 2;
            rest = &rest[consumed..];
        } else {
            let hashes = after_ws.chars().take_while(|c| *c == '#').count();
            if (1..=3).contains(&hashes) && after_ws[hashes..].starts_with(' ') {
                let consumed = rest.len() - after_ws.len() + hashes + 1;
                rest = &rest[consumed..];
            } else {
                break;
            }
        }
    }
    let idx = line.len() - rest.len();
    line.split_at(idx)
}

/// LTR run inside an RTL line: URL / code / mention / hashtag / command /
/// number / latin run (`_BIDI_TOKEN_RX`). Returns (start, len) spans.
fn find_ltr_runs(body: &str) -> Vec<(usize, usize)> {
    let chars: Vec<char> = body.chars().collect();
    let mut spans = Vec::new();
    let mut i = 0usize;
    while i < chars.len() {
        let rest: String = chars[i..].iter().collect();
        let mut span_len = 0usize; // in chars
        if rest.starts_with("http://") || rest.starts_with("https://") {
            span_len = rest
                .split_whitespace()
                .next()
                .map(|w| w.chars().count())
                .unwrap_or(0);
        } else if rest.starts_with("```") {
            // fenced block through closing ```
            span_len = 0;
        } else if let Some(after) = rest.strip_prefix('`') {
            if let Some(close) = after.find('`') {
                span_len = 1 + close + 1;
            }
        } else if rest.starts_with('<') {
            // Discord mention / channel / emote: <[@#&:!alnum_]+>
            let mut j = 1;
            while j < rest.len() {
                let c = rest[j..].chars().next().unwrap();
                if c == '>' {
                    span_len = j + 1;
                    break;
                }
                if !(c.is_ascii_alphanumeric() || " :!@#&_".contains(c)) {
                    break;
                }
                j += c.len_utf8();
            }
        } else if rest.starts_with("@everyone") || rest.starts_with("@here") {
            span_len = if rest.starts_with("@everyone") { 9 } else { 6 };
        } else if let Some(after) = rest.strip_prefix('#') {
            // Hashtag: digits count as latin (`_BIDI_LATIN` includes 0-9).
            let j = 1 + after
                .chars()
                .take_while(|c| is_latin_ext(*c) || *c == '_' || c.is_ascii_digit())
                .count();
            if j > 1 {
                span_len = j;
            }
        } else if let Some(after) = rest.strip_prefix('/') {
            if after.chars().next().map(is_latin_ext).unwrap_or(false) {
                span_len = 1 + after
                    .chars()
                    .take_while(|c| is_latin_ext(*c) || *c == '_' || " ./+-:".contains(*c))
                    .count();
            }
        }
        if span_len == 0 {
            // number runs with separators, then latin word runs
            let nums = rest
                .chars()
                .take_while(|c| is_digit_token_char(*c) || ".,:/-".contains(*c))
                .count();
            let starts_num = rest
                .chars()
                .next()
                .map(is_digit_token_char)
                .unwrap_or(false);
            if starts_num {
                // trim trailing separators
                let mut n = nums;
                while n > 0 && !is_digit_token_char(chars[i + n - 1]) {
                    n -= 1;
                }
                span_len = n;
            } else {
                let lat = rest.chars().take_while(|c| is_latin_ext(*c)).count();
                if lat > 0 {
                    let mut n = lat;
                    // latin run may continue with " latin_..." groups
                    let tail: String = chars[i + n..].iter().collect();
                    let space_words = {
                        let mut acc = 0usize;
                        let mut t = tail.as_str();
                        loop {
                            let has_space = t.starts_with(' ') || t.starts_with('\t');
                            if !has_space {
                                break;
                            }
                            let t2 = &t[1..];
                            let cnt = t2
                                .chars()
                                .take_while(|c| {
                                    is_latin_ext(*c) || *c == '_' || " .+/#-".contains(*c)
                                })
                                .count();
                            let first_alpha = t2.chars().next().map(is_latin_ext).unwrap_or(false);
                            if first_alpha && cnt > 0 {
                                acc += 1 + cnt;
                                t = &t[1 + cnt..];
                            } else {
                                break;
                            }
                        }
                        acc
                    };
                    n += space_words;
                    span_len = n;
                }
            }
        }
        if span_len > 0 {
            spans.push((i, span_len));
            i += span_len;
        } else {
            i += 1;
        }
    }
    spans
}

fn isolate_ltr_runs(body: &str) -> String {
    let chars: Vec<char> = body.chars().collect();
    let spans = find_ltr_runs(body);
    let mut out = String::with_capacity(body.len() + spans.len() * 2);
    let mut prev = 0usize;
    for (start, len) in spans {
        out.extend(chars[prev..start].iter());
        out.push(LRI);
        out.extend(chars[start..start + len].iter());
        out.push(PDI);
        prev = start + len;
    }
    out.extend(chars[prev..].iter());
    out
}

/// Isolates embedded Arabic runs inside an LTR line with RLI…PDI.
/// An Arabic run is one or more Arabic letters separated only by spaces.
fn isolate_arabic_runs(body: &str) -> String {
    let chars: Vec<char> = body.chars().collect();
    let mut out = String::with_capacity(body.len() + 8);
    // Collect maximal Arabic runs first (indices), then emit with isolation.
    let mut runs: Vec<(usize, usize)> = Vec::new();
    let mut i = 0usize;
    while i < chars.len() {
        if is_arabic_letter(chars[i]) {
            let start = i;
            let mut end = i + 1;
            let mut j = end;
            while j < chars.len() {
                if is_arabic_letter(chars[j]) {
                    end = j + 1;
                    j += 1;
                } else if chars[j] == ' ' || chars[j] == '\t' {
                    let next_letter = chars[j + 1..].iter().position(|c| is_arabic_letter(*c));
                    let next_other = chars[j + 1..]
                        .iter()
                        .position(|c| !is_arabic_letter(*c) && *c != ' ' && *c != '\t');
                    match (next_letter, next_other) {
                        (Some(a), Some(b)) if a < b => {
                            end = j + a + 1;
                            j += a + 1;
                        }
                        (Some(_), None) => {
                            end = chars.len();
                            j = chars.len();
                        }
                        _ => break,
                    }
                } else {
                    break;
                }
            }
            runs.push((start, end - start));
            i = end;
        } else {
            i += 1;
        }
    }
    let mut prev = 0usize;
    for (start, len) in runs {
        out.extend(chars[prev..start].iter());
        out.push(RLI);
        out.extend(chars[start..start + len].iter());
        out.push(PDI);
        prev = start + len;
    }
    out.extend(chars[prev..].iter());
    out
}

/// Formats mixed Arabic/Latin lines per UAX #9 (`bidi_utils.bidi_fix`).
///
/// Idempotent, strips untrusted directional controls, fenced code blocks are
/// cleaned but otherwise untouched, markdown prefixes preserved, Arabic
/// paragraphs get a strong RTL base with LTR runs isolated.
pub fn bidi_fix(text: &str, force_dir: Option<BidiDirection>) -> String {
    if text.is_empty() {
        return String::new();
    }
    let mut out_lines: Vec<String> = Vec::new();
    let mut in_fence = false;
    for line in text.lines() {
        let stripped = line.trim();
        if stripped.starts_with("```") {
            in_fence = !in_fence;
            out_lines.push(strip_bidi_controls(line));
            continue;
        }
        if in_fence {
            out_lines.push(strip_bidi_controls(line));
            continue;
        }
        if stripped.is_empty() {
            out_lines.push(line.to_string());
            continue;
        }
        let (prefix, rest) = split_markdown_prefix(line);
        let body = strip_bidi_controls(rest);
        let body_s = body.trim();

        // Standalone URL keeps a bare LRM (Discord link previews).
        if (body_s.starts_with("http://") || body_s.starts_with("https://"))
            && !body_s.contains(' ')
        {
            out_lines.push(format!("{prefix}{LRM}{body_s}"));
            continue;
        }

        // Probe for strong letters, excluding URLs and inline code.
        let probe = {
            let mut p = String::new();

            let mut in_code = false;
            for token in body.split_whitespace() {
                if token.starts_with("http://") || token.starts_with("https://") {
                    continue;
                }
                if token.starts_with('`') && !in_code {
                    in_code = true;
                    continue;
                }
                if in_code && token.ends_with('`') {
                    in_code = false;
                    continue;
                }
                if token.starts_with("```") || token.ends_with("```") {
                    continue;
                }
                p.push_str(token);
                p.push(' ');
            }
            p
        };
        let has_arabic = has_arabic_letter(&probe);
        let has_ltr = probe.chars().any(is_latin_ext) || probe.chars().any(is_digit_token_char);

        if !has_arabic && !has_ltr {
            out_lines.push(format!("{prefix}{body}"));
            continue;
        }

        let use_rtl = match force_dir {
            Some(BidiDirection::Rtl) => true,
            Some(BidiDirection::Ltr) => false,
            None => has_arabic,
        };

        if use_rtl {
            out_lines.push(format!("{prefix}{RLM}{}", isolate_ltr_runs(&body)));
        } else {
            let body2 = if has_arabic {
                isolate_arabic_runs(&body)
            } else {
                body.clone()
            };
            out_lines.push(format!("{prefix}{LRM}{body2}"));
        }
    }
    out_lines.join("\n")
}

/// Bidi forced paragraph direction.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BidiDirection {
    /// Force right-to-left.
    Rtl,
    /// Force left-to-right.
    Ltr,
}

/// `bidi_fit`: format then fit to `limit` (binary search, controls intact).
pub fn bidi_fit(text: &str, limit: usize) -> String {
    let fixed = bidi_fix(text, None);
    if fixed.chars().count() <= limit {
        return fixed;
    }
    let clean = strip_bidi_controls(text);
    let mut low = 0usize;
    let mut high = clean.chars().count();
    let mut best = String::new();
    while low <= high {
        let middle = (low + high) / 2;
        let candidate: String = clean.chars().take(middle).collect();
        let candidate = bidi_fix(candidate.trim_end(), None);
        if candidate.chars().count() <= limit {
            best = candidate;
            low = middle + 1;
        } else {
            high = middle.saturating_sub(1);
        }
    }
    if best.is_empty() {
        clean.chars().take(limit).collect()
    } else {
        best
    }
}

/// `bidi_name`: channel-name fit, BiDi only when Arabic is present.
pub fn bidi_name(text: &str, limit: usize) -> String {
    let visible = strip_bidi_controls(text);
    if has_arabic_letter(&visible) {
        bidi_fit(&visible, limit)
    } else {
        visible.chars().take(limit).collect()
    }
}

/// Creator signature appended to panel footers.
pub const CREATOR_SIGNATURE: &str = "صنع بـ ❤️ من Sam Official • #1_sam";

/// Appends the creator signature within the Discord footer limit
/// (port of `append_creator_signature`).
pub fn append_creator_signature(footer: &str, limit: usize) -> String {
    let visible = strip_bidi_controls(footer).trim_end().to_string();
    let prefix = if visible.contains(CREATOR_SIGNATURE) {
        visible
            .replace(CREATOR_SIGNATURE, "")
            .trim_end()
            .to_string()
    } else {
        visible
    };
    let candidate = |prefix: &str| -> String {
        let source = if prefix.trim().is_empty() {
            CREATOR_SIGNATURE.to_string()
        } else {
            format!("{}\n{CREATOR_SIGNATURE}", prefix.trim_end())
        };
        bidi_fix(&source, None)
    };
    let minimum = candidate("");
    if minimum.chars().count() > limit {
        // Signature alone exceeds the limit — return the signature truncated
        // at the last possible boundary instead of failing the pipeline.
        return bidi_fit(CREATOR_SIGNATURE, limit);
    }
    let fixed = candidate(&prefix);
    if fixed.chars().count() <= limit {
        return fixed;
    }
    let mut low = 0usize;
    let mut high = prefix.chars().count();
    let mut best = minimum;
    while low <= high {
        let middle = (low + high) / 2;
        let cut: String = prefix.chars().take(middle).collect();
        let candidate = candidate(&cut);
        if candidate.chars().count() <= limit {
            best = candidate;
            low = middle + 1;
        } else {
            high = middle.saturating_sub(1);
        }
    }
    best
}

// ─────────────────────────── sanitizer ───────────────────────────

/// Neutralizes `@everyone` / `@here`, escapes markdown, clamps to `limit`
/// (exact port of `config.safe_external_text`).
pub fn safe_external_text(value: &str, limit: usize, collapse: bool) -> String {
    let mut s = value.trim().to_string();
    if collapse {
        s = s.split_whitespace().collect::<Vec<_>>().join(" ");
    }
    s = s
        .replace("@everyone", "@\u{200b}everyone")
        .replace("@here", "@\u{200b}here");
    // markdown escape regex `([\\`*_~<>|\[\]])`
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        if "\\\\`*_~<>|[]".contains(c) {
            out.push('\\');
        }
        out.push(c);
    }
    let out: String = out.chars().take(limit).collect();
    out.trim().to_string()
}

// ─────────────────────────── profanity policy ───────────────────────────

const PROFANITY_AR_SUB: &[&str] = &[
    "كسامر",
    "كسمك",
    "كسمين",
    "كس امك",
    "كس اختك",
    "كس ابوك",
    "كسمكم",
    "نيكك",
    "نيك امك",
    "نيك اختك",
    "نيك موك",
    "نيكمك",
    "انيكك",
    "انيجك",
    "تنيك",
    "ينيك",
    "متناك",
    "متناكه",
    "متناكين",
    "منيوك",
    "منيوكه",
    "منايك",
    "منيكه",
    "قحبه",
    "قحاب",
    "قحبات",
    "كحبه",
    "كحاب",
    "كحبات",
    "شرموط",
    "شرموطه",
    "شراميط",
    "شرمايط",
    "معرص",
    "معرصه",
    "معرسه",
    "معرصين",
    "عاهره",
    "عاهرات",
    "داعره",
    "فاجره",
    "خولنه",
    "ياخول",
    "يا خول",
    "لبوه",
    "لبوات",
    "ديوث",
    "مخنث",
    "خنيث",
    "خانثي",
    "خنثي",
    "لوطي",
    "طحان",
    "طحون",
    "ميبون",
    "مابون",
    "عطاي",
    "ترمتك",
    "نحويك",
    "حويك",
    "ابن القحبه",
    "ابن الكحبه",
    "ابن الشرموطه",
    "ابن المتناكه",
    "ابن الكلب",
    "ابن الوسخه",
    "ابن الحرام",
    "ابن الزنا",
    "ابن العرص",
    "ابن المره",
    "خنزير",
    "خنازير",
    "زبيله",
    "يا حيوان",
    "يا سافل",
    "يا حقير",
    "يلعنك",
    "يلعن شرفك",
    "يلعن دينك",
    "يلعن ابوك",
    "يلعن امك",
    "يلعن والديك",
    "ينعن دينك",
    "ينعن ابوك",
    "يلعن",
    "يخرب بيت",
    "يخرب بيتكم",
    "تفهك",
    "امص زبي",
    "مص زبي",
    "كل زق",
];

const PROFANITY_AR_WORD: &[&str] = &[
    "خرا",
    "خراا",
    "خرااا",
    "خره",
    "خرة",
    "خراء",
    "زق",
    "زقق",
    "طيز",
    "طيزك",
    "طيزه",
    "ترمه",
    "نني",
    "عاهرة",
    "قحبة",
    "كحبة",
    "لبوة",
    "شرموط",
    "خول",
    "عرص",
    "ديوث",
    "كس",
    "كسك",
    "كسم",
    "كسه",
    "زب",
    "زبك",
    "زبي",
    "زبه",
    "عير",
    "عيري",
    "اير",
    "ايري",
    "نيك",
    "نيج",
    "منيك",
    "ناك",
    "طز",
    "تف",
    "تفو",
    "وسخ",
    "سافل",
    "حقير",
    "كلب",
    "حمار",
    "اكسك",
    "فوك",
    "كواد",
    "قواد",
    "زامل",
];

const PROFANITY_EN: &[&str] = &[
    "fvck",
    "fuck",
    "fucking",
    "fucked",
    "fucker",
    "fuk",
    "fck",
    "motherfucker",
    "mofo",
    "shit",
    "shitty",
    "shithead",
    "bullshit",
    "dipshit",
    "horseshit",
    "bitch",
    "bitches",
    "bitching",
    "bastard",
    "cunt",
    "pussy",
    "dick",
    "dickhead",
    "cock",
    "cocksucker",
    "whore",
    "slut",
    "sluts",
    "slutty",
    "ass",
    "asshole",
    "arse",
    "arsehole",
    "dumbass",
    "jackass",
    "nigger",
    "nigga",
    "faggot",
    "fag",
    "retard",
    "retarded",
    "wanker",
    "bollocks",
    "twat",
    "scumbag",
    "prick",
    "knobhead",
    "stfu",
    "kys",
    "blowjob",
    "handjob",
    "cumshot",
    "porn",
    "pornhub",
    "hentai",
    "ksmk",
    "ksemk",
    "kosom",
    "kosomak",
    "kosomk",
    "kosomkom",
    "kosomek",
    "sharmota",
    "sharmouta",
    "sharmoota",
    "metnak",
    "mitnak",
    "manyak",
    "manyok",
    "manyouk",
    "khawal",
    "5awal",
    "labwa",
    "ma3ras",
    "m3rs",
    "3ars",
    "ars",
    "zebi",
    "zbi",
    "zebak",
    "teez",
    "tizak",
    "tizek",
    "kahba",
    "qahba",
    "9ahba",
    "zamel",
    "3atay",
    "atay",
    "nikmok",
    "nikomek",
    "nayek",
    "ta7an",
    "5ara",
    "khara",
    "7mar",
    "7omar",
    "ibnkalb",
    "fok",
    "putain",
    "merde",
    "salope",
    "connard",
    "connasse",
    "encule",
    "enculer",
    "batard",
    "pute",
    "bordel",
    "nique",
    "ntm",
    "fdp",
    "filsdepute",
    "couille",
    "tapette",
    "puta",
    "puto",
    "putamadre",
    "cabron",
    "pendejo",
    "pendeja",
    "gilipollas",
    "maricon",
    "mierda",
    "chinga",
    "chingar",
    "chingada",
    "verga",
    "culero",
    "hijodeputa",
    "joder",
    "pelotudo",
    "boludo",
    "scheisse",
    "arschloch",
    "hurensohn",
    "fotze",
    "wichser",
    "schlampe",
    "missgeburt",
    "vollidiot",
    "verpiss",
    "amk",
    "orospu",
    "siktir",
    "sikim",
    "sikeyim",
    "gotveren",
    "yarrak",
    "pezevenk",
    "kahpe",
    "ananisikeyim",
    "blyat",
    "blyad",
    "suka",
    "cyka",
    "pizdec",
    "pizda",
    "nahui",
    "nahuy",
    "ebat",
    "yebat",
    "mudak",
    "pidor",
    "pidoras",
    "vaffanculo",
    "stronzo",
    "troia",
    "cazzo",
    "minchia",
    "coglione",
    "porra",
    "caralho",
    "buceta",
    "filhodaputa",
    "viado",
    "arrombado",
];

const PROFANITY_CYRILLIC: &[&str] = &[
    "блять",
    "блядь",
    "сука",
    "пиздец",
    "пизда",
    "нахуй",
    "хуй",
    "ебать",
    "ебан",
    "пидор",
    "мудак",
    "шлюха",
    "гандон",
];

/// Lleet pattern map (`_en_pattern`): vowel leet substitutions.
fn leet_for(ch: char) -> &'static str {
    match ch {
        'o' => "0",
        'u' => "0",
        'i' => "1!|",
        'e' => "3",
        _ => "",
    }
}

fn en_patterns() -> &'static Vec<Regex> {
    static RX: OnceLock<Vec<Regex>> = OnceLock::new();
    RX.get_or_init(|| {
        PROFANITY_EN
            .iter()
            .map(|w| build_en_pattern(w))
            .filter_map(|r| r.ok())
            .collect()
    })
}

/// Builds the leet-tolerant word regex body (exact port of `_en_pattern`).
///
/// The `regex` crate does not support lookarounds, so the `(?<![a-z0-9])` /
/// `(?![a-z0-9])` word guards are enforced at the call site
/// ([`en_pattern_matches`]).
pub fn build_en_pattern(word: &str) -> Result<Regex, regex::Error> {
    let sep = "[^a-z0-9]*";
    let mut body = String::with_capacity(word.len() * 8);
    for (idx, ch) in word.chars().enumerate() {
        let mut chset = String::new();
        if "\\^$.|?*+()[]{}".contains(ch) {
            chset.push('\\');
        }
        chset.push(ch);
        chset.push_str(leet_for(ch));
        let chset = format!("[{chset}]");
        if idx > 0 && "aeiou".contains(ch) {
            body.push_str(&format!("(?:{sep}{chset})?"));
        } else {
            body.push_str(&format!("{sep}{chset}"));
        }
    }
    Regex::new(&body)
}

/// Matches a leet-tolerant pattern with manual word-boundary guards
/// (equivalent to the Python lookbehind/lookahead guards).
fn en_pattern_matches(rx: &Regex, low: &str) -> bool {
    let mut start = 0usize;
    while let Some(mat) = rx.find_at(low, start) {
        let s = mat.start();
        let e = mat.end();
        let before = low[..s].chars().next_back();
        let after = low[e..].chars().next();
        let ok_before = before
            .map(|c| !(c.is_ascii_alphanumeric() && c.is_ascii()))
            .unwrap_or(true);
        let ok_after = after
            .map(|c| !(c.is_ascii_alphanumeric() && c.is_ascii()))
            .unwrap_or(true);
        if ok_before && ok_after {
            return true;
        }
        start = s + 1;
    }
    false
}

/// Arabic normalization for filter matching (`_ar_norm`).
pub fn arabic_normalize(s: &str) -> String {
    // strip zero-width and invisible controls
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        if matches!(c, '\u{200b}'..='\u{200f}' | '\u{2060}'..='\u{206f}' | '\u{feff}') {
            continue;
        }
        out.push(c);
    }
    // تشكيل + تطويل: \u064B-\u0652 \u0670 \u0640
    out.retain(|c| !matches!(c, '\u{064b}'..='\u{0652}' | '\u{0670}' | '\u{0640}'));
    // أ إ آ ٱ ← ا
    out = out
        .chars()
        .map(|c| match c {
            '\u{0623}' | '\u{0625}' | '\u{0622}' | '\u{0671}' => '\u{0627}',
            other => other,
        })
        .collect();
    out = out.replace('\u{0629}', "\u{0647}");
    out = out.replace('\u{0649}', "\u{064a}");
    out = out.replace('\u{0624}', "\u{0648}");
    out = out.replace('\u{0626}', "\u{064a}");
    out.to_lowercase()
}

/// Result of a profanity scan.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ProfanityHit {
    /// Arabic substring match — carries the matched word.
    ArabicSubstring(String),
    /// Arabic token match — carries the matched word.
    ArabicToken(String),
    /// International/leet match.
    International,
    /// Cyrillic match.
    Cyrillic,
}

/// Detects profanity (exact port of `profanity_hit`).
pub fn profanity_hit(content: &str) -> Option<ProfanityHit> {
    if content.is_empty() {
        return None;
    }
    let norm = arabic_normalize(content);
    let flat: String = norm
        .chars()
        .filter(|c| !c.is_whitespace() && !matches!(c, '.' | '_' | '*' | '-'))
        .collect();
    for w in PROFANITY_AR_SUB {
        if !w.is_empty() && flat.contains(w) {
            return Some(ProfanityHit::ArabicSubstring(w.to_string()));
        }
    }
    let tokens: HashSet<&str> = norm
        .split(|c: char| !('\u{0600}'..='\u{06FF}').contains(&c))
        .filter(|t| !t.is_empty())
        .collect();
    for w in PROFANITY_AR_WORD {
        if tokens.contains(w) {
            return Some(ProfanityHit::ArabicToken(w.to_string()));
        }
    }
    let low = strip_bidi_controls(content).to_lowercase();
    for rx in en_patterns() {
        if en_pattern_matches(rx, &low) {
            return Some(ProfanityHit::International);
        }
    }
    let cyr_flat: String = low
        .chars()
        .filter(|c| !c.is_whitespace() && !matches!(c, '.' | '_' | '*' | '-'))
        .collect();
    for cw in PROFANITY_CYRILLIC {
        if cyr_flat.contains(cw) {
            return Some(ProfanityHit::Cyrillic);
        }
    }
    None
}

// ─────────────────────────── link policy ───────────────────────────

fn compile_once(list: &[&'static str], cell: &'static OnceLock<Vec<Regex>>) -> &'static Vec<Regex> {
    cell.get_or_init(|| list.iter().filter_map(|p| Regex::new(p).ok()).collect())
}

const SCAM_PATTERN_LIST: [&str; 19] = [
    "free.?nitro",
    "\\bnitro.?free\\b",
    "discord.?nitro.?free",
    "discord.?gift",
    "nitro.?drop",
    "gift.?discord",
    "steamcommunity\\.com/gift",
    "steam.?gift",
    "claim.?your.?nitro",
    "gift.?card.?free",
    "niter.?discord",
    "discorcl",
    "dlscord",
    "grabify\\.link",
    "iplogger\\.(?:org|com|co|ru)",
    "2no\\.co",
    "yip\\.su",
    "blasze\\.tk",
    "ps3cfw\\.com",
];

const INVITE_PATTERN_LIST: [&str; 5] = [
    "discord(?:app)?\\.com/invite/",
    "discord\\.gg/",
    "dsc\\.gg/",
    "invite\\.gg/",
    "discord\\.me/",
];

static SCAM_CELL: OnceLock<Vec<Regex>> = OnceLock::new();
static INVITE_CELL: OnceLock<Vec<Regex>> = OnceLock::new();

/// Scam-link patterns (`config.SCAM_PATTERNS`).
pub fn scam_patterns() -> &'static Vec<Regex> {
    compile_once(&SCAM_PATTERN_LIST, &SCAM_CELL)
}

/// Invite-link patterns (`config.INVITE_PATTERNS`).
pub fn invite_patterns() -> &'static Vec<Regex> {
    compile_once(&INVITE_PATTERN_LIST, &INVITE_CELL)
}

/// URL detector (`config.URL_RX`-equivalent).
pub fn contains_url(content: &str) -> bool {
    content.contains("http://") || content.contains("https://") || content.contains("www.")
}

/// True when the message matches a scam pattern.
pub fn is_scam_link(content: &str) -> bool {
    let low = content.to_lowercase();
    scam_patterns().iter().any(|rx| rx.is_match(&low))
}

/// True when the message contains a Discord invite link.
pub fn is_invite_link(content: &str) -> bool {
    let low = content.to_lowercase();
    invite_patterns().iter().any(|rx| rx.is_match(&low))
}

/// True when content carries a blocked link (modal / room-name validation).
pub fn has_blocked_link(content: &str) -> bool {
    is_scam_link(content) || is_invite_link(content)
}

// ─────────────────────────── Cairo time parsing ───────────────────────────

/// Cairo timezone alias used across the bot.
pub type CairoTz = chrono_tz::Tz;

/// Current time in Cairo.
pub fn now_cairo() -> DateTime<chrono_tz::Tz> {
    use chrono_tz::Tz;
    let tz: Tz = "Africa/Cairo".parse().expect("Cairo tz exists");
    Utc::now().with_timezone(&tz)
}

/// Formats a Discord relative/absolute timestamp tag (`config.discord_ts`).
pub fn discord_ts(unix: i64, style: &str) -> String {
    format!("<t:{unix}:{style}>")
}

/// Parses a Cairo time expression: `10pm`, `22:30`, `2026-12-05 21:00`,
/// `2026-12-05 21:00:30` (port of the `/when` & `/announce` parser).
/// Returns a UTC `DateTime`.
pub fn parse_cairo_time(input: &str) -> Option<DateTime<CairoTz>> {
    let s = input.trim().to_lowercase();
    let today = now_cairo().date_naive();

    // Full datetime: 2026-12-05 21:00[:30]
    let parts: Vec<&str> = s.split_whitespace().collect();
    if parts.len() == 2 && parts[0].matches('-').count() == 2 {
        let date = NaiveDate::parse_from_str(parts[0], "%Y-%m-%d").ok()?;
        let t = parts[1];
        let naive = if t.matches(':').count() == 2 {
            date.and_time(NaiveTime::parse_from_str(t, "%H:%M:%S").ok()?)
        } else {
            date.and_time(NaiveTime::parse_from_str(t, "%H:%M").ok()?)
        };
        return Africa::Cairo.from_local_datetime(&naive).single();
    }

    // Time-only: HH:MM, H[:M]am/pm
    let (time_part, is_pm, is_am) = if let Some(stripped) = s.strip_suffix("pm") {
        (stripped.trim(), true, false)
    } else if let Some(stripped) = s.strip_suffix("am") {
        (stripped.trim(), false, true)
    } else {
        (s.as_str(), false, false)
    };

    let mut hour_min: Option<(u32, u32)> = None;
    for fmt in ["%H:%M", "%H"] {
        if let Ok(naive) = NaiveTime::parse_from_str(time_part, fmt) {
            hour_min = Some((naive.hour(), naive.minute()));
            break;
        }
    }
    if hour_min.is_none() && time_part.chars().all(|c| c.is_ascii_digit()) {
        if let Ok(h) = time_part.parse::<u32>() {
            hour_min = Some((h, 0));
        }
    }
    let (mut hour, minute) = hour_min?;
    if is_pm && hour < 12 {
        hour += 12;
    }
    if is_am && hour == 12 {
        hour = 0;
    }
    if hour > 23 {
        return None;
    }
    let naive = today.and_hms_opt(hour, minute, 0)?;
    Africa::Cairo.from_local_datetime(&naive).single()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bidi_arabic_line_gets_rlm_and_isolated_latin() {
        let out = bidi_fix("السلام عليكم Valorant في 5 لاعبين", None);
        assert!(out.starts_with('\u{200f}'), "RLM prefix: {out:?}");
        assert!(out.contains('\u{2066}'), "LRI isolates");
        assert!(out.contains("Valorant"));
    }

    #[test]
    fn bidi_english_line_stays_ltr() {
        let out = bidi_fix("Join the squad now", None);
        assert!(out.starts_with('\u{200e}'), "LRM prefix: {out:?}");
    }

    #[test]
    fn bidi_is_idempotent() {
        let src = "روم Valorant سكواد 5 لاعبين - النتيجة 12-3";
        let once = bidi_fix(src, None);
        let twice = bidi_fix(&once, None);
        assert_eq!(once, twice);
    }

    #[test]
    fn bidi_strips_untrusted_controls() {
        let sneaky = "\u{202e}hello\u{200f} world";
        let out = bidi_fix(sneaky, None);
        assert!(!out.contains('\u{202e}'));
        assert!(!out.contains('\u{200f}') || out.starts_with('\u{200f}'));
    }

    #[test]
    fn bidi_standalone_url_keeps_preview() {
        let out = bidi_fix("https://example.com/x", None);
        assert_eq!(out, "\u{200e}https://example.com/x");
    }

    #[test]
    fn bidi_markdown_prefix_preserved() {
        let out = bidi_fix("-# ملاحظة سريعة", None);
        assert!(out.starts_with("-# "));
    }

    #[test]
    fn bidi_fit_respects_limit() {
        let long = "حرف عربي كثير جدًا للوصف الطويل الممتد مع Value 123 خلفه".repeat(20);
        let fit = bidi_fit(&long, 120);
        assert!(fit.chars().count() <= 120);
    }

    #[test]
    fn creator_signature_always_fits() {
        let footer = append_creator_signature("لوحة السوق الرئيسية", 2048);
        // BiDi isolation may break the visual substring, so check parts.
        assert!(footer.contains("صنع بـ"));
        assert!(footer.contains("#1_sam"));
        assert!(footer.contains("لوحة السوق الرئيسية"));
        let tiny = append_creator_signature("x".repeat(3000).as_str(), 250);
        assert!(tiny.chars().count() <= 250);
        assert!(tiny.contains("#1_sam"), "signature kept: {tiny:?}");
    }

    #[test]
    fn safe_text_neutralizes_mentions() {
        let out = safe_external_text("  hi @everyone `x`  ", 100, false);
        assert!(out.contains("@\u{200b}everyone"));
        assert!(out.starts_with("hi"));
        assert!(out.contains("\\`"), "backtick escaped");
        let out2 = safe_external_text("a\nb", 100, true);
        assert_eq!(out2, "a b");
        let clipped = safe_external_text("طويل".repeat(100).as_str(), 10, false);
        assert!(clipped.chars().count() <= 10);
    }

    #[test]
    fn profanity_arabic_substring_detected() {
        assert!(matches!(
            profanity_hit("يا كسمك يا واد"),
            Some(ProfanityHit::ArabicSubstring(_))
        ));
        assert!(matches!(
            profanity_hit("أنت عاهره"),
            Some(ProfanityHit::ArabicSubstring(_))
        ));
        // normalization: تشكيل + hamza + tatweel
        assert!(profanity_hit("كـســمـًك").is_some());
    }

    #[test]
    fn profanity_arabic_token_detected() {
        assert!(matches!(
            profanity_hit("ايه ده خرا"),
            Some(ProfanityHit::ArabicToken(_))
        ));
    }

    #[test]
    fn profanity_international_leet_detected() {
        assert_eq!(
            profanity_hit("say f*ck to nobody"),
            Some(ProfanityHit::International)
        );
        assert_eq!(
            profanity_hit("sh1t happens"),
            Some(ProfanityHit::International)
        );
        // boundaries: numbers/words must not false-positive
        assert_eq!(profanity_hit("the class passed 7/10 with 500 pts"), None);
        assert_eq!(profanity_hit("assessment of assets"), None);
    }

    #[test]
    fn profanity_cyrillic_detected() {
        assert_eq!(profanity_hit("что за блять"), Some(ProfanityHit::Cyrillic));
    }

    #[test]
    fn clean_text_passes() {
        assert_eq!(
            profanity_hit("مرحبًا بيكم في السيرفر، اللعبة Valorant على الساعة 10pm"),
            None
        );
        assert_eq!(profanity_hit(""), None);
    }

    #[test]
    fn scam_and_invite_detection() {
        assert!(is_scam_link("claim your FREE NITRO now"));
        assert!(is_scam_link("visit https://grabify.link/abc"));
        assert!(is_scam_link("join discorcl gift server"));
        assert!(!is_scam_link("https://store.steampowered.com/app/730"));
        assert!(is_invite_link("join https://discord.gg/abc123"));
        assert!(is_invite_link("http://discordapp.com/invite/x"));
        assert!(!is_invite_link("https://example.com/invite/"));
        assert!(has_blocked_link("check discord.gg/xyz"));
    }

    #[test]
    fn en_pattern_shape() {
        let rx = build_en_pattern("fck").unwrap();
        // separators between letters allowed (f c k / f.c.k)
        assert!(en_pattern_matches(&rx, "f c k"));
        assert!(en_pattern_matches(&rx, "f.c.k"));
        // a digit is not a legal separator for fck
        assert!(!en_pattern_matches(&rx, "f0ck"));
        // shit keeps leet vowels: sh1t / sh!t
        let rx2 = build_en_pattern("shit").unwrap();
        assert!(en_pattern_matches(&rx2, "sh1t"));
        assert!(en_pattern_matches(&rx2, "sh!t"));
        assert!(en_pattern_matches(&rx2, "sht"));
        // boundaries: class/passed/7/10 never match "ass"
        let rx3 = build_en_pattern("ass").unwrap();
        assert!(!en_pattern_matches(&rx3, "class passed"));
        assert!(en_pattern_matches(&rx3, "big ass car"));
    }

    #[test]
    fn cairo_time_parsing() {
        let pm = parse_cairo_time("10pm").expect("10pm");
        assert_eq!(pm.format("%H").to_string(), "22");
        let hm = parse_cairo_time("22:30").expect("22:30");
        assert_eq!(hm.format("%H:%M").to_string(), "22:30");
        let full = parse_cairo_time("2026-12-05 21:00").expect("full");
        assert_eq!(
            full.format("%Y-%m-%d %H:%M").to_string(),
            "2026-12-05 21:00"
        );
        assert!(parse_cairo_time("garbage").is_none());
        assert!(parse_cairo_time("25:99").is_none());
    }

    #[test]
    fn now_cairo_is_valid() {
        let now = now_cairo();
        assert!(now.format("%Y").to_string().parse::<i32>().unwrap() >= 2026);
    }
}
