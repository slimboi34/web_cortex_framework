//! Result hygiene for the agent surfaces (2.11, tool servers).
//!
//! Every text a tool, resource or prompt sends to a model or an agent CLI, and every error
//! message, passes [`Hygiene::clean`]: the app's declared secret values are replaced by
//! `[secret:NAME]` (with their base64 and URL-encoded forms), credential-shaped text is masked
//! (`Authorization` values, bearer tokens, `api_key=`/`token=`/`password=` parameters, URL
//! passwords, quoted JSON passwords), and characters a reader cannot see but a model reads are
//! removed ([`strip_invisible`]). The rules are those of the shared Python guard core
//! (`python/webcortex/guard/_core.py`); a test runs the shared vectors
//! (`tests/agent_security_vectors.json`, sections `redaction` and `invisible`) against both.
//!
//! Every scan is linear: the patterns are matched by hand with bounded runs, so a hostile
//! message cannot make cleaning quadratic. With no secret declared and printable ASCII text,
//! cleaning is one pass over the bytes and returns the text borrowed.

use std::borrow::Cow;

use base64::Engine as _;
use percent_encoding::{AsciiSet, NON_ALPHANUMERIC, utf8_percent_encode};
use serde_json::Value;

/// The mask written in place of a credential that matched a pattern.
pub const MASK: &str = "[redacted]";
/// Values shorter than this are not registered: they would scrub ordinary words.
pub const MIN_REDACT: usize = 6;
const MAX_VALUE: usize = 4096;
const MAX_URL_PASSWORD: usize = 256;

/// Python's `urllib.parse.quote(s, safe="")`: everything but `A-Za-z0-9-._~`.
const QUOTE_ALL: &AsciiSet = &NON_ALPHANUMERIC.remove(b'-').remove(b'.').remove(b'_').remove(b'~');
/// `quote(s)` (safe `/`).
const QUOTE_PATH: &AsciiSet = &QUOTE_ALL.remove(b'/');
/// `quote_plus(s, safe="")` before spaces become `+`.
const QUOTE_PLUS: &AsciiSet = &QUOTE_ALL.remove(b' ');

/// Whether `value` (trimmed) is a placeholder rather than a secret, as the core's
/// `_PLACEHOLDERS`: such a value is not registered, since it would scrub ordinary text.
pub fn is_placeholder(value: &str) -> bool {
    let v = value.trim().to_ascii_lowercase();
    let words = ["changeme", "change-me", "change_me", "change me", "replaceme", "replace-me", "replace_me",
                 "replace me", "todo", "secret", "password", "token", "test", "example", "placeholder", "dummy",
                 "none", "null", "undefined", "..."];
    words.contains(&v.as_str())
        || (!v.is_empty() && v.chars().all(|c| c == 'x'))
        || (!v.is_empty() && v.chars().all(|c| c == '*'))
        || v.starts_with("your-") || v.starts_with("your_") || v.starts_with("your ")
        || (v.starts_with('<') && v.ends_with('>'))
        || (v.starts_with("${") && v.ends_with('}'))
}

/// The forms of a secret value scrubbed: itself; its URL-encoded forms, with upper- and
/// lower-case hex; its hex (both cases); its JSON `\u` escaping of non-ASCII characters; and its
/// standard and URL-safe base64 (padded or not) at every byte offset: the characters a base64
/// stream holds for the value wherever it starts, so `base64("bot:" + secret)`, a Basic
/// credential, is caught as well as `base64(secret)` (review round 1, decision D2). Forms
/// shorter than [`MIN_REDACT`] are dropped, and offset base64 slices shorter than 8.
pub fn forms(value: &str) -> Vec<String> {
    let mut out = vec![value.to_string()];
    for encoded in [
        utf8_percent_encode(value, QUOTE_ALL).to_string(),
        utf8_percent_encode(value, QUOTE_PLUS).to_string().replace(' ', "+"),
        utf8_percent_encode(value, QUOTE_PATH).to_string(),
    ] {
        out.push(lower_percent_hex(&encoded));
        out.push(encoded);
    }
    let hex: String = value.bytes().map(|b| format!("{b:02x}")).collect();
    out.push(hex.to_ascii_uppercase());
    out.push(hex);
    if !value.is_ascii() {
        let escaped: String = value
            .encode_utf16()
            .map(|u| if u < 0x80 { (u as u8 as char).to_string() } else { format!("\\u{u:04x}") })
            .collect();
        out.push(escaped.clone());
        out.push(escaped.replace("\\u", "\\U").to_string());
    }
    let n = value.len();
    for engine in [&base64::engine::general_purpose::STANDARD, &base64::engine::general_purpose::URL_SAFE] {
        let b = engine.encode(value.as_bytes());
        out.push(b.trim_end_matches('=').to_string());
        out.push(b);
        for k in 0..3usize {
            let mut bytes = vec![0u8; k];
            bytes.extend_from_slice(value.as_bytes());
            let enc = engine.encode(&bytes);
            // The characters whose six bits all fall inside the value.
            let (from, to) = ((8 * k).div_ceil(6), (8 * (k + n)) / 6);
            if to > from && to - from >= 8 && to <= enc.len() {
                out.push(enc[from..to].to_string());
            }
        }
    }
    out.retain(|f| f.len() >= MIN_REDACT);
    out.sort();
    out.dedup();
    out
}

/// `%C3%A4` as `%c3%a4`.
fn lower_percent_hex(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        out.push(c);
        if c == '%' {
            for _ in 0..2 {
                if let Some(h) = chars.next() {
                    out.push(h.to_ascii_lowercase());
                }
            }
        }
    }
    out
}

/// Values registered after start-up, process-wide: a secret Python reloaded (a rotated
/// `NAME_FILE`, a refreshed token). Every [`Hygiene`] masks these as well as its own, so the
/// list follows rotation (review round 1: a rotated value reached the model raw).
static ROTATED: std::sync::LazyLock<std::sync::RwLock<Vec<(String, String)>>> =
    std::sync::LazyLock::new(Default::default);

/// Register `value` under `name` for every app in the process (see [`ROTATED`]).
pub fn register(name: &str, value: &str) {
    let mut h = Hygiene::default();
    h.add(name, value);
    if h.values.is_empty() {
        return;
    }
    let mut all = ROTATED.write().unwrap_or_else(|p| p.into_inner());
    all.extend(h.values);
    all.sort_by(|a, b| b.0.len().cmp(&a.0.len()).then_with(|| a.0.cmp(&b.0)));
    all.dedup_by(|a, b| a.0 == b.0);
}

/// The declared secret values and the credential patterns, applied to outgoing text.
#[derive(Debug, Default, Clone)]
pub struct Hygiene {
    /// `(form, NAME)`, longest first.
    values: Vec<(String, String)>,
}

impl Hygiene {
    /// Register `value` under `name` (ignored when shorter than [`MIN_REDACT`] or a placeholder).
    pub fn add(&mut self, name: &str, value: &str) {
        if value.len() < MIN_REDACT || is_placeholder(value) {
            return;
        }
        let mut new: Vec<(String, String)> = forms(value).into_iter().map(|f| (f, name.to_string())).collect();
        let trimmed = value.trim();
        if trimmed != value && trimmed.len() >= MIN_REDACT {
            new.extend(forms(trimmed).into_iter().map(|f| (f, name.to_string())));
        }
        self.values.extend(new);
        self.values.sort_by(|a, b| b.0.len().cmp(&a.0.len()).then_with(|| a.0.cmp(&b.0)));
        self.values.dedup_by(|a, b| a.0 == b.0);
    }

    /// The names registered, sorted (never the values).
    pub fn names(&self) -> Vec<String> {
        let mut n: Vec<String> = self.values.iter().map(|(_, n)| n.clone()).collect();
        n.sort();
        n.dedup();
        n
    }

    /// Resolve each declared secret the way the Python core does (the environment variable,
    /// else the file named by `NAME_FILE`, one trailing newline removed) and register it.
    pub fn from_env(secrets: &[crate::manifest::SecretDef], env: impl Fn(&str) -> Option<String>) -> Self {
        let mut h = Hygiene::default();
        for s in secrets {
            if let Some(value) = resolve_secret(&s.name, &env) {
                h.add(&s.name, &value);
            }
        }
        h
    }

    /// `text` with invisible characters removed, then registered values replaced, then
    /// credential patterns masked (decision D2: stripping first, so a secret interleaved with
    /// zero-width characters is whole again when the scrub looks for it).
    pub fn clean<'a>(&self, text: &'a str) -> Cow<'a, str> {
        let stripped = strip_invisible(text);
        let scrubbed = match &stripped {
            Cow::Borrowed(t) => self.scrub(t),
            Cow::Owned(t) => Cow::Owned(self.scrub(t).into_owned()),
        };
        match scrubbed {
            // A scrub that decoded `\u` escapes may have revealed invisible characters.
            Cow::Owned(s) if !s.is_ascii() => Cow::Owned(strip_invisible(&s).into_owned()),
            other => other,
        }
    }

    /// Registered values and credential patterns only.
    pub fn scrub<'a>(&self, text: &'a str) -> Cow<'a, str> {
        // This app's values first, then the ones registered since start (each list longest
        // first); no copy of either is made.
        let rotated = ROTATED.read().unwrap_or_else(|p| p.into_inner());
        let values = || self.values.iter().chain(rotated.iter());
        // Text that spells characters as JSON `\u` escapes (escaped on purpose, or the raw
        // text of a body that could not be parsed) is read decoded when that reveals a secret.
        if text.contains("\\u") && values().next().is_some() {
            let decoded = decode_u_escapes(text);
            if decoded != text && values().any(|(f, _)| decoded.contains(f.as_str())) {
                return Cow::Owned(self.scrub_with(values(), &decoded).into_owned());
            }
        }
        self.scrub_with(values(), text)
    }

    fn scrub_with<'a, 'v>(&self, values: impl Iterator<Item = &'v (String, String)>, text: &'a str) -> Cow<'a, str> {
        let mut out: Cow<'a, str> = Cow::Borrowed(text);
        for (form, name) in values {
            if out.contains(form.as_str()) {
                out = Cow::Owned(out.replace(form.as_str(), &format!("[secret:{name}]")));
            }
        }
        if !may_hold_a_credential(&out) {
            return out;
        }
        let s = mask_url_passwords(&out);
        let s = mask_after_keys(&s, AUTH_KEYS, Mode::Header);
        let s = mask_bare_schemes(&s);
        let s = mask_quoted_passwords(&s);
        let s = mask_after_keys(&s, PARAM_KEYS, Mode::Param);
        if s == *out { out } else { Cow::Owned(s) }
    }

    /// Registered values (and their forms) replaced in raw bytes: a binary resource that holds a
    /// secret (review round 1: blobs were sent as they were).
    pub fn scrub_bytes<'a>(&self, bytes: &'a [u8]) -> Cow<'a, [u8]> {
        let rotated = ROTATED.read().unwrap_or_else(|p| p.into_inner());
        let mut out: Cow<'a, [u8]> = Cow::Borrowed(bytes);
        for (form, name) in self.values.iter().chain(rotated.iter()) {
            let needle = form.as_bytes();
            if needle.is_empty() || out.len() < needle.len() {
                continue;
            }
            if out.windows(needle.len()).any(|w| w == needle) {
                let mask = format!("[secret:{name}]").into_bytes();
                let mut next = Vec::with_capacity(out.len());
                let mut i = 0;
                while i < out.len() {
                    if out[i..].starts_with(needle) {
                        next.extend_from_slice(&mask);
                        i += needle.len();
                    } else {
                        next.push(out[i]);
                        i += 1;
                    }
                }
                out = Cow::Owned(next);
            }
        }
        out
    }

    /// Clean every string in `value` (object keys too), in place. Returns whether anything changed.
    pub fn clean_value(&self, value: &mut Value) -> bool {
        match value {
            Value::String(s) => match self.clean(s) {
                Cow::Owned(c) => {
                    *s = c;
                    true
                }
                Cow::Borrowed(_) => false,
            },
            Value::Array(items) => items.iter_mut().fold(false, |acc, v| self.clean_value(v) | acc),
            Value::Object(map) => {
                let mut changed = false;
                let dirty: Vec<String> =
                    map.keys().filter(|k| matches!(self.clean(k), Cow::Owned(_))).cloned().collect();
                for k in dirty {
                    if let Some(v) = map.remove(&k) {
                        map.insert(self.clean(&k).into_owned(), v);
                        changed = true;
                    }
                }
                for v in map.values_mut() {
                    changed |= self.clean_value(v);
                }
                changed
            }
            _ => false,
        }
    }
}

/// A declared secret's value: the variable, else the file `NAME_FILE` names (64 KiB at most).
pub fn resolve_secret(name: &str, env: &impl Fn(&str) -> Option<String>) -> Option<String> {
    if let Some(v) = env(name).filter(|v| !v.is_empty()) {
        return Some(v);
    }
    let path = env(&format!("{name}_FILE"))?;
    let mut text = std::fs::read(path).ok().map(|b| String::from_utf8_lossy(&b[..b.len().min(64 * 1024)]).into_owned())?;
    if text.ends_with('\n') {
        text.pop();
    }
    if text.ends_with('\r') {
        text.pop();
    }
    (!text.is_empty()).then_some(text)
}

/// `text` with JSON `\uXXXX` escapes (and surrogate pairs) decoded; a lone surrogate becomes
/// U+FFFD. Other backslashes are kept.
pub fn decode_u_escapes(text: &str) -> String {
    let b = text.as_bytes();
    let hex4 = |i: usize| -> Option<u32> {
        let s = text.get(i..i + 4)?;
        if s.bytes().all(|c| c.is_ascii_hexdigit()) { u32::from_str_radix(s, 16).ok() } else { None }
    };
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    let mut copied = 0;
    while i + 1 < b.len() {
        if b[i] == b'\\' && (b[i + 1] == b'u' || b[i + 1] == b'U') && let Some(u) = hex4(i + 2) {
            out.push_str(&text[copied..i]);
            let mut used = 6;
            let c = if (0xD800..0xDC00).contains(&u) {
                match (b.get(i + 6..i + 8), hex4(i + 8)) {
                    (Some(b"\\u") | Some(b"\\U"), Some(lo)) if (0xDC00..0xE000).contains(&lo) => {
                        used = 12;
                        char::from_u32(0x10000 + ((u - 0xD800) << 10) + (lo - 0xDC00))
                    }
                    _ => None,
                }
            } else {
                char::from_u32(u)
            };
            out.push(c.unwrap_or('\u{FFFD}'));
            i += used;
            copied = i;
            continue;
        }
        i += 1;
    }
    out.push_str(&text[copied..]);
    out
}

/// A cheap pre-check: no pattern can match text without one of these (case-insensitive).
fn may_hold_a_credential(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    ["://", "auth", "bearer", "basic", "key", "token", "secret", "pass", "pwd", "sig"].iter().any(|n| lower.contains(n))
}

fn is_word(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

/// `scheme://user:PASSWORD@` -> `scheme://user:[redacted]@`.
fn mask_url_passwords(text: &str) -> String {
    let b = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut copied = 0;
    let mut i = 0;
    while let Some(off) = text[i..].find("://") {
        let start = i + off + 3;
        let mut j = start;
        // user: [^:/@\s]{0,256}
        while j < b.len() && j - start < 256 && !matches!(b[j], b':' | b'/' | b'@') && !b[j].is_ascii_whitespace() {
            j += 1;
        }
        if j < b.len() && b[j] == b':' {
            let pw = j + 1;
            let mut k = pw;
            // password: [^@\s/] (RFC 3986 userinfo holds no "/", as the shared core has it): a
            // scan from one "://" stops at the next, so "://" repeated is linear (review round 1:
            // it scanned 256 bytes per "://", 0.7 s/MB).
            while k < b.len() && k - pw < MAX_URL_PASSWORD && !matches!(b[k], b'@' | b'/') && !b[k].is_ascii_whitespace() {
                k += 1;
            }
            if k < b.len() && b[k] == b'@' && k > pw && &text[pw..k] != MASK {
                out.push_str(&text[copied..pw]);
                out.push_str(MASK);
                copied = k;
                i = k;
                continue;
            }
        }
        i = start;
    }
    out.push_str(&text[copied..]);
    out
}

const AUTH_KEYS: &[&str] = &["proxy-authorization", "authorization"];
const PARAM_KEYS: &[&str] = &[
    "api_key", "api-key", "apikey", "access_token", "access-token", "accesstoken", "auth_token", "auth-token",
    "authtoken", "refresh_token", "refresh-token", "refreshtoken", "client_secret", "client-secret", "clientsecret",
    "x-api-key", "password", "passwd", "signature", "secret", "token", "pwd", "sig",
];
const SCHEMES: &[&str] = &["bearer", "basic", "token", "digest"];

#[derive(Clone, Copy, PartialEq)]
enum Mode {
    /// `Authorization: [scheme ]value`; the value ends at whitespace or `,;"'}`.
    Header,
    /// `key=value` / `key: value`; the value ends at whitespace or `&#"',;}`.
    Param,
}

fn starts_with_ci(hay: &[u8], needle: &str) -> bool {
    hay.len() >= needle.len() && hay[..needle.len()].eq_ignore_ascii_case(needle.as_bytes())
}

fn skip_spaces(b: &[u8], mut i: usize, max: usize) -> usize {
    let start = i;
    while i < b.len() && i - start < max && b[i].is_ascii_whitespace() {
        i += 1;
    }
    i
}

fn already_masked(rest: &[u8]) -> bool {
    starts_with_ci(rest, MASK) || starts_with_ci(rest, "[secret:")
}

/// Mask the value after any of `keys` followed by an optional quote, `:` or `=`, and an
/// optional quote (and, for a header, an optional scheme word).
fn mask_after_keys(text: &str, keys: &[&str], mode: Mode) -> String {
    let b = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut copied = 0;
    let mut i = 0;
    while i < b.len() {
        let boundary = i == 0 || (!is_word(b[i - 1]) && (mode != Mode::Param || b[i - 1] != b'['));
        let key = if boundary { keys.iter().find(|k| starts_with_ci(&b[i..], k)) } else { None };
        let Some(key) = key else {
            i += 1;
            continue;
        };
        let mut j = i + key.len();
        if j < b.len() && (b[j] == b'"' || b[j] == b'\'') {
            j += 1;
        }
        j = skip_spaces(b, j, 8);
        if j >= b.len() || !(b[j] == b':' || b[j] == b'=') {
            i += 1;
            continue;
        }
        j = skip_spaces(b, j + 1, 8);
        if j < b.len() && (b[j] == b'"' || b[j] == b'\'') {
            j += 1;
        }
        if mode == Mode::Header
            && let Some(scheme) = SCHEMES.iter().find(|s| starts_with_ci(&b[j..], s))
        {
            let after = j + scheme.len();
            let spaced = skip_spaces(b, after, 8);
            if spaced > after && spaced < b.len() && !is_value_end(b[spaced], mode) {
                j = spaced;
            }
        }
        if already_masked(&b[j..]) {
            i = j;
            continue;
        }
        let mut k = j;
        while k < b.len() && k - j < MAX_VALUE && !is_value_end(b[k], mode) {
            k += 1;
        }
        if k == j {
            i += 1;
            continue;
        }
        // Keep the run on a char boundary (values are ASCII-delimited; a multibyte char ends it).
        while !text.is_char_boundary(k) {
            k -= 1;
        }
        out.push_str(&text[copied..j]);
        out.push_str(MASK);
        copied = k;
        i = k;
    }
    out.push_str(&text[copied..]);
    out
}

fn is_value_end(c: u8, mode: Mode) -> bool {
    c.is_ascii_whitespace()
        || match mode {
            Mode::Header => matches!(c, b',' | b';' | b'"' | b'\'' | b'}'),
            Mode::Param => matches!(c, b'&' | b'#' | b'"' | b'\'' | b',' | b';' | b'}'),
        }
}

/// A bare `Bearer <token>` / `Basic <token>` (six or more token characters).
fn mask_bare_schemes(text: &str) -> String {
    let b = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut copied = 0;
    let mut i = 0;
    while i < b.len() {
        let boundary = i == 0 || !is_word(b[i - 1]);
        let scheme = if boundary { ["bearer", "basic"].into_iter().find(|s| starts_with_ci(&b[i..], s)) } else { None };
        let Some(scheme) = scheme else {
            i += 1;
            continue;
        };
        let after = i + scheme.len();
        let j = skip_spaces(b, after, 8);
        let mut k = j;
        while k < b.len() && k - j < MAX_VALUE && (b[k].is_ascii_alphanumeric() || b"._~+/=:-".contains(&b[k])) {
            k += 1;
        }
        if j == after || k - j < 6 || already_masked(&b[j..]) {
            i += 1;
            continue;
        }
        out.push_str(&text[copied..j]);
        out.push_str(MASK);
        copied = k;
        i = k;
    }
    out.push_str(&text[copied..]);
    out
}

/// `"password": "..."` (and secret, token, api_key, apikey, passwd) in JSON text.
fn mask_quoted_passwords(text: &str) -> String {
    let b = text.as_bytes();
    let keys = ["password", "passwd", "secret", "token", "api_key", "apikey"];
    let mut out = String::with_capacity(text.len());
    let mut copied = 0;
    let mut i = 0;
    while i < b.len() {
        if b[i] != b'"' {
            i += 1;
            continue;
        }
        let Some(key) = keys.iter().find(|k| starts_with_ci(&b[i + 1..], k) && b.get(i + 1 + k.len()) == Some(&b'"'))
        else {
            i += 1;
            continue;
        };
        let mut j = skip_spaces(b, i + 2 + key.len(), 8);
        if j >= b.len() || b[j] != b':' {
            i += 1;
            continue;
        }
        j = skip_spaces(b, j + 1, 8);
        if j >= b.len() || b[j] != b'"' {
            i += 1;
            continue;
        }
        let v = j + 1;
        let mut k = v;
        while k < b.len() && k - v < MAX_VALUE && b[k] != b'"' {
            k += 1;
        }
        if k >= b.len() || b[k] != b'"' || &text[v..k] == MASK {
            i += 1;
            continue;
        }
        out.push_str(&text[copied..v]);
        out.push_str(MASK);
        copied = k;
        i = k + 1;
    }
    out.push_str(&text[copied..]);
    out
}

fn emoji_like(c: char) -> bool {
    let cp = c as u32;
    (0x1F000..=0x1FAFF).contains(&cp)
        || (0x2600..=0x27BF).contains(&cp)
        || (0x2300..=0x23FF).contains(&cp)
        || (0x2B00..=0x2BFF).contains(&cp)
        || matches!(cp, 0xFE0F | 0x200D | 0x2640 | 0x2642 | 0x2695 | 0x2696 | 0x2708 | 0x2764)
        || (0x1F3FB..=0x1F3FF).contains(&cp)
}

fn invisible(c: char) -> bool {
    let cp = c as u32;
    (0xE0000..=0xE007F).contains(&cp)
        || (0x202A..=0x202E).contains(&cp)
        || (0x2066..=0x2069).contains(&cp)
        || matches!(cp, 0x200B | 0x200C | 0x200E | 0x200F | 0xFEFF)
        || (0x2060..=0x2064).contains(&cp)
        || (cp < 0x20 && c != '\n' && c != '\t')
        || (0x7F..=0x9F).contains(&cp)
}

/// `text` without characters a reader can't see but a model reads: the Unicode tag block,
/// bidi embeddings, overrides and isolates, zero-width spaces and marks, U+2060-2064, U+FEFF
/// and C0/C1 controls except newline and tab. A zero-width joiner survives only between emoji,
/// where it builds one picture.
pub fn strip_invisible(text: &str) -> Cow<'_, str> {
    if text.bytes().all(|b| (0x20..0x7F).contains(&b) || b == b'\n' || b == b'\t') {
        return Cow::Borrowed(text);
    }
    if !text.chars().any(|c| invisible(c) || c == '\u{200D}') {
        return Cow::Borrowed(text);
    }
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len());
    for (i, &c) in chars.iter().enumerate() {
        if c == '\u{200D}' {
            let before = i.checked_sub(1).map(|j| chars[j]);
            let after = chars.get(i + 1).copied();
            if before.is_some_and(emoji_like) && after.is_some_and(emoji_like) {
                out.push(c);
            }
            continue;
        }
        if !invisible(c) {
            out.push(c);
        }
    }
    if out == text { Cow::Borrowed(text) } else { Cow::Owned(out) }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vectors() -> Value {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../tests/agent_security_vectors.json");
        serde_json::from_str(&std::fs::read_to_string(path).expect("the shared vectors file")).expect("JSON")
    }

    #[test]
    fn the_shared_redaction_vectors_hold() {
        for case in vectors()["redaction"].as_array().expect("redaction") {
            let mut h = Hygiene::default();
            for (name, value) in case["secrets"].as_object().expect("secrets") {
                h.add(name, value.as_str().expect("str"));
            }
            let text = case["text"].as_str().expect("text");
            let shown = h.scrub(text);
            for absent in case["absent"].as_array().expect("absent") {
                assert!(!shown.contains(absent.as_str().unwrap()), "{absent} survived in {shown:?}");
            }
            for present in case.get("present").and_then(|p| p.as_array()).into_iter().flatten() {
                assert!(shown.contains(present.as_str().unwrap()), "{present} missing from {shown:?}");
            }
            assert_eq!(h.scrub(&shown), shown, "scrubbing twice changed {shown:?}");
        }
    }

    #[test]
    fn the_shared_invisible_vectors_hold() {
        for case in vectors()["invisible"].as_array().expect("invisible") {
            let text = case["text"].as_str().expect("text");
            assert_eq!(strip_invisible(text), case["expected"].as_str().expect("expected"), "{text:?}");
        }
    }

    #[test]
    fn placeholders_and_short_values_are_not_registered() {
        let mut h = Hygiene::default();
        for v in ["xxxxxxxxxx", "changeme", "<your-token>", "${TOKEN}", "abc", "******"] {
            h.add("T", v);
        }
        assert!(h.names().is_empty());
        assert_eq!(h.scrub("changeme xxxxxxxxxx"), "changeme xxxxxxxxxx");
    }

    #[test]
    fn values_nested_in_json_are_cleaned_keys_too() {
        let mut h = Hygiene::default();
        h.add("TOKEN", "sk-live-0123456789");
        let mut v = serde_json::json!({"a": ["x sk-live-0123456789 y", {"sk-live-0123456789": "\u{202e}z"}], "n": 1});
        assert!(h.clean_value(&mut v));
        let s = v.to_string();
        assert!(!s.contains("sk-live") && !s.contains('\u{202e}'), "{s}");
        assert!(s.contains("[secret:TOKEN]"));
    }

    #[test]
    fn secret_files_are_read_and_the_newline_dropped() {
        let dir = std::env::temp_dir().join(format!("wc-hygiene-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = dir.join("t");
        std::fs::write(&file, "from-a-file-value\n").unwrap();
        let path = file.to_string_lossy().to_string();
        let env = |k: &str| (k == "T_FILE").then(|| path.clone());
        assert_eq!(resolve_secret("T", &env).as_deref(), Some("from-a-file-value"));
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn plain_ascii_without_secrets_is_borrowed() {
        let h = Hygiene::default();
        assert!(matches!(h.clean("a plain result, 42 rows"), Cow::Borrowed(_)));
        assert!(matches!(strip_invisible("line\nnext\ttab"), Cow::Borrowed(_)));
    }

    #[test]
    fn secrets_are_masked_in_every_registered_form() {
        // Review round 1 (wc-exec 02): base64 at offsets (a Basic "user:token"), hex, lower-case
        // percent-encoding, JSON escapes, and a copy interleaved with zero-width spaces.
        use base64::engine::general_purpose::{STANDARD, URL_SAFE};
        let v = "sk-live-Q7f3Kp9Zt2Wm8Xv4";
        let mut h = Hygiene::default();
        h.add("T", v);
        let leaks = [
            STANDARD.encode(format!("bot:{v}")),
            STANDARD.encode(format!("x{v}")),
            STANDARD.encode(format!("xy{v}")),
            URL_SAFE.encode(format!("x{v}")),
            format!("{}-and-more", STANDARD.encode(v)),
            v.bytes().map(|b| format!("{b:02x}")).collect(),
            v.bytes().map(|b| format!("{b:02X}")).collect(),
            v.replace('-', "\\u002d"),
            v.chars().map(|c| c.to_string()).collect::<Vec<_>>().join("\u{200b}"),
        ];
        for leak in leaks {
            let out = h.clean(&format!("value: {leak} end")).into_owned();
            assert!(out.contains("[secret:T]"), "{leak} -> {out}");
        }
        let mut u = Hygiene::default();
        u.add("U", "pässwört-Value-12345678");
        for leak in ["p%c3%a4ssw%c3%b6rt-Value-12345678", "p\\u00e4ssw\\u00f6rt-Value-12345678"] {
            assert!(u.clean(leak).contains("[secret:U]"), "{leak}");
        }
    }

    #[test]
    fn a_rotated_value_is_masked_by_every_hygiene() {
        let h = Hygiene::default();
        let fresh = "rotated-value-ZZZZ9999YYYY-hygiene-test";
        assert!(h.clean(fresh).contains(fresh));
        register("ROTATED_TEST", fresh);
        assert_eq!(h.clean(&format!("auth {fresh}")), "auth [secret:ROTATED_TEST]");
    }

    #[test]
    fn bytes_are_scrubbed_of_registered_values() {
        let mut h = Hygiene::default();
        h.add("T", "blob-secret-0123456789");
        let raw = b"\x00\x01header:blob-secret-0123456789\xff".to_vec();
        let out = h.scrub_bytes(&raw);
        assert_eq!(&*out, b"\x00\x01header:[secret:T]\xff".as_slice());
        assert!(matches!(h.scrub_bytes(b"nothing here"), Cow::Borrowed(_)));
    }

    #[test]
    fn repeated_url_schemes_are_linear() {
        // Review round 1 (wc-exec 12): "://" repeated cost 256 steps a byte.
        let h = Hygiene::default();
        let hostile = "://".repeat(1_000_000);
        let started = std::time::Instant::now();
        let _ = h.clean(&hostile);
        assert!(started.elapsed() < std::time::Duration::from_secs(2), "{:?}", started.elapsed());
        assert_eq!(h.clean("https://user:pw/x@host/"), "https://user:pw/x@host/", "a / ends the password");
        assert_eq!(h.clean("https://user:hunter2@host/"), "https://user:[redacted]@host/");
    }

    #[test]
    fn u_escapes_decode_with_surrogates() {
        assert_eq!(decode_u_escapes("a\\u00e4b"), "a\u{e4}b");
        assert_eq!(decode_u_escapes("\\ud83d\\ude00"), "\u{1F600}");
        assert_eq!(decode_u_escapes("x\\udce9y"), "x\u{FFFD}y");
        assert_eq!(decode_u_escapes("no escapes \\n here"), "no escapes \\n here");
    }

    #[test]
    fn hostile_text_is_cleaned_in_linear_time() {
        let h = Hygiene::default();
        for unit in ["://a:", "Authorization: ", "token=", "bearer ", "\"password\": \"", "\u{202e}\u{200d}"] {
            let text = unit.repeat(200_000 / unit.len().max(1));
            let started = std::time::Instant::now();
            let _ = h.clean(&text);
            assert!(started.elapsed() < std::time::Duration::from_secs(2), "{unit:?} took {:?}", started.elapsed());
        }
    }
}
