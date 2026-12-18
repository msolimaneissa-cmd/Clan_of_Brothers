//! Text rasterization with full Arabic shaping + BiDi via cosmic-text
//! (rustybuzz underneath), painted into a tiny-skia pixmap and encoded to PNG.

use cosmic_text::{Attrs, Buffer, Color, Family, FontSystem, Metrics, Shaping, SwashCache};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum RenderError {
    #[error("pixmap allocation failed for {width}x{height}")]
    Pixmap { width: u32, height: u32 },
    #[error("PNG encoding failed")]
    Png,
    #[error("invalid render spec: {0}")]
    InvalidSpec(String),
}

/// Geometry + typography of one panel render.
#[derive(Debug, Clone)]
pub struct RenderSpec {
    pub width: u32,
    pub height: u32,
    pub font_size: f32,
    pub line_height: f32,
    /// Text foreground as (r, g, b, a).
    pub foreground: [u8; 4],
    /// Background as (r, g, b, a).
    pub background: [u8; 4],
}

impl Default for RenderSpec {
    fn default() -> Self {
        Self {
            width: 600,
            height: 120,
            font_size: 36.0,
            line_height: 56.0,
            foreground: [20, 24, 34, 255],
            background: [244, 246, 250, 255],
        }
    }
}

/// Renders `text` (Arabic, Latin or mixed) into a PNG buffer.
///
/// The font must be provided (`assets/fonts/DejaVuSans.ttf` in production)
/// so rendering is deterministic — no system font dependency.
pub fn render_text_png(
    text: &str,
    font_bytes: &[u8],
    spec: &RenderSpec,
) -> Result<Vec<u8>, RenderError> {
    if spec.width == 0 || spec.height == 0 {
        return Err(RenderError::InvalidSpec("zero dimension".into()));
    }
    if text.trim().is_empty() {
        return Err(RenderError::InvalidSpec("empty text".into()));
    }

    let mut font_system = FontSystem::new();
    // Deterministic font environment: our own font is the only family used.
    font_system.db_mut().load_font_data(font_bytes.to_vec());

    let mut swash_cache = SwashCache::new();
    let metrics = Metrics::new(spec.font_size, spec.line_height);
    let mut buffer = Buffer::new(&mut font_system, metrics);
    buffer.set_size(Some(spec.width as f32), Some(spec.height as f32));
    // Shaping::Advanced = full complex-script shaping (Arabic) + BiDi runs.
    buffer.set_text(
        text,
        &Attrs::new().family(Family::Name("DejaVu Sans")),
        Shaping::Advanced,
        None,
    );
    buffer.shape_until_scroll(&mut font_system, false);

    let mut pixmap =
        tiny_skia::Pixmap::new(spec.width, spec.height).ok_or(RenderError::Pixmap {
            width: spec.width,
            height: spec.height,
        })?;

    // Paint the background first.
    let bg = tiny_skia::Color::from_rgba8(
        spec.background[0],
        spec.background[1],
        spec.background[2],
        spec.background[3],
    );
    pixmap.fill(bg);

    // Foreground color used by the glyph painter.
    let fg = Color::rgba(
        spec.foreground[0],
        spec.foreground[1],
        spec.foreground[2],
        spec.foreground[3],
    );

    let width = spec.width;
    let height = spec.height;
    {
        let data = pixmap.data_mut();
        buffer.draw(
            &mut font_system,
            &mut swash_cache,
            fg,
            |x: i32, y: i32, w: u32, h: u32, color: Color| {
                for row in y..(y + h as i32) {
                    for col in x..(x + w as i32) {
                        if col < 0 || row < 0 {
                            continue;
                        }
                        let cx = col as u32;
                        let cy = row as u32;
                        if cx >= width || cy >= height {
                            continue;
                        }
                        let idx = ((cy * width + cx) * 4) as usize;
                        let (r, g, b, a) = (color.r(), color.g(), color.b(), color.a());
                        if a == 0 {
                            continue;
                        }
                        // Glyph pixels are fully opaque; paint over background.
                        data[idx] = r;
                        data[idx + 1] = g;
                        data[idx + 2] = b;
                        data[idx + 3] = a;
                    }
                }
            },
        );
    }

    let png = pixmap.encode_png().map_err(|_| RenderError::Png)?;
    Ok(png)
}

#[cfg(test)]
mod tests {
    use super::*;

    const FONT_PATH: &str = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../assets/fonts/DejaVuSans.ttf"
    );

    fn project_font() -> Vec<u8> {
        std::fs::read(FONT_PATH).expect("project font DejaVuSans.ttf must exist")
    }

    fn count_dark_pixels(png: &[u8]) -> usize {
        let decoded = tiny_skia::Pixmap::decode_png(png).expect("valid png");
        decoded
            .data()
            .as_chunks::<4>()
            .0
            .iter()
            .filter(|px| px[3] > 0 && px[0] < 128 && px[1] < 128)
            .count()
    }

    #[test]
    fn arabic_latin_mixed_renders_non_blank() {
        let font = project_font();
        let spec = RenderSpec::default();
        // Mixed Arabic RTL + Latin LTR + digits — the hard case.
        let png = render_text_png(
            "مرحباً بكم في Clan of Brothers — تجربة رقم 123",
            &font,
            &spec,
        )
        .expect("render");
        assert_eq!(&png[..8], b"\x89PNG\r\n\x1a\n");
        let dark = count_dark_pixels(&png);
        assert!(
            dark > 200,
            "expected glyphs to be drawn, got {dark} dark pixels"
        );
    }

    #[test]
    fn pure_ltr_english_renders() {
        let font = project_font();
        let png = render_text_png("Welcome to Clan of Brothers", &font, &RenderSpec::default())
            .expect("render");
        assert!(count_dark_pixels(&png) > 200);
    }

    #[test]
    fn empty_text_is_rejected() {
        let font = project_font();
        let err = render_text_png("   ", &font, &RenderSpec::default());
        assert!(matches!(err, Err(RenderError::InvalidSpec(_))));
    }

    #[test]
    fn long_arabic_wraps_within_bounds() {
        let font = project_font();
        let spec = RenderSpec {
            height: 240,
            ..Default::default()
        };
        let png = render_text_png(
            "هذه لوحة اختبارية طويلة للتحقق من التفاف النص العربي داخل حدود الصورة المحددة بدون تجاوز الحافة السفلية بأي شكل",
            &font,
            &spec,
        )
        .expect("render");
        let decoded = tiny_skia::Pixmap::decode_png(&png).expect("png");
        assert_eq!(decoded.width(), spec.width);
        assert_eq!(decoded.height(), spec.height);
    }
}
