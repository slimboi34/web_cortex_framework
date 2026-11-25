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

/// The literal forms of a secret value searched for, as the shared core's `_forms`: itself,
/// lower- and upper-cased; its hex (both cases); its JSON string escapings (ASCII-only and not,
/// `\/` for `/`, every UTF-16 unit as `\uXXXX` in either case); and its percent-encodings
/// (`quote`, `quote_plus`, `quote` with `/` safe) with upper- and lower-case hex. Forms shorter
/// than [`MIN_REDACT`] are dropped; the rest are longest first.
pub fn forms(value: &str) -> Vec<String> {
    let mut out = vec![value.to_string(), value.to_lowercase(), value.to_uppercase()];
    let hex: String = value.bytes().map(|b| format!("{b:02x}")).collect();
    out.push(hex.to_ascii_uppercase());
    out.push(hex);
    out.push(json_escape(value, true));
    out.push(json_escape(value, false));
    out.push(value.replace('/', "\\/"));
    let units: Vec<u16> = value.encode_utf16().collect();
    out.push(units.iter().map(|u| format!("\\u{u:04x}")).collect());
    out.push(units.iter().map(|u| format!("\\u{u:04X}")).collect());
    for encoded in [
        utf8_percent_encode(value, QUOTE_ALL).to_string(),
        utf8_percent_encode(value, QUOTE_PLUS).to_string().replace(' ', "+"),
        utf8_percent_encode(value, QUOTE_PATH).to_string(),
    ] {
        out.push(lower_percent_hex(&encoded));
        out.push(encoded);
    }
    keep(out)
}

/// The base64 fragments of a value: for each of the three alignments it can have inside a longer
/// encoded string (`"user:" + secret` in a Basic header, a secret inside an encoded JSON blob),
/// the characters fixed by the value alone, in the standard and URL-safe alphabets.
pub fn fragments(value: &str) -> Vec<String> {
    let raw = value.as_bytes();
    let mut out = Vec::new();
    for offset in 0..3usize {
        let mut bytes = vec![0u8; offset];
        bytes.extend_from_slice(raw);
        let encoded = base64::engine::general_purpose::STANDARD.encode(&bytes);
        let (from, to) = ((offset * 8).div_ceil(6), ((offset + raw.len()) * 8) / 6);
        if to > from && to <= encoded.len() {
            let fragment = &encoded[from..to];
            out.push(fragment.replace('+', "-").replace('/', "_"));
            out.push(fragment.to_string());
        }
    }
    keep(out)
}

fn keep(mut forms: Vec<String>) -> Vec<String> {
    forms.retain(|f| f.chars().count() >= MIN_REDACT);
    forms.sort_by(|a, b| b.len().cmp(&a.len()).then_with(|| a.cmp(b)));
    forms.dedup();
    forms
}

/// The inside of `json.dumps(value)` (`ascii`: non-ASCII as `\uXXXX`, else kept).
fn json_escape(value: &str, ascii: bool) -> String {
    let mut out = String::with_capacity(value.len() + 8);
    for c in value.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c if ascii && !c.is_ascii() => {
                let mut units = [0u16; 2];
                for u in c.encode_utf16(&mut units) {
                    out.push_str(&format!("\\u{u:04x}"));
                }
            }
            c => out.push(c),
        }
    }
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

/// HTML5 named character references for ASCII characters (`/` is `&sol;`), as the shared core's
/// `_named_entities` takes them from Python's `html.entities.html5` (names ending in `;`).
const NAMED_REFS: &[(char, &[&str])] = &[
    ('\t', &["Tab;"]),
    ('\n', &["NewLine;"]),
    ('!', &["excl;"]),
    ('"', &["QUOT;", "quot;"]),
    ('#', &["num;"]),
    ('$', &["dollar;"]),
    ('%', &["percnt;"]),
    ('&', &["AMP;", "amp;"]),
    ('\'', &["apos;"]),
    ('(', &["lpar;"]),
    (')', &["rpar;"]),
    ('*', &["ast;", "midast;"]),
    ('+', &["plus;"]),
    (',', &["comma;"]),
    ('.', &["period;"]),
    ('/', &["sol;"]),
    (':', &["colon;"]),
    (';', &["semi;"]),
    ('<', &["LT;", "lt;"]),
    ('=', &["equals;"]),
    ('>', &["GT;", "gt;"]),
    ('?', &["quest;"]),
    ('@', &["commat;"]),
    ('[', &["lbrack;", "lsqb;"]),
    ('\\', &["bsol;"]),
    (']', &["rbrack;", "rsqb;"]),
    ('^', &["Hat;"]),
    ('_', &["UnderBar;", "lowbar;"]),
    ('`', &["DiacriticalGrave;", "grave;"]),
    ('{', &["lbrace;", "lcub;"]),
    ('|', &["VerticalLine;", "verbar;", "vert;"]),
    ('}', &["rbrace;", "rcub;"]),
];

/// One way a character of a value may be written in a mixed encoding.
#[derive(Debug, Clone)]
enum Alt {
    /// These characters, ignoring case.
    Lit(String),
    /// `&#NNN;`, up to eight leading zeros.
    Dec(u32),
    /// `&#xHH;`, up to eight leading zeros, either case.
    Hex(u32),
}

/// Values this long or shorter are also matched in mixed encodings (`_FLEX_MAX`).
const FLEX_MAX: usize = 256;

/// For each character of a value, the ways it may be written in a mixed encoding, as the core's
/// `_flex`: plain, percent-encoded once or twice (`%25XX`), an HTML character reference (decimal,
/// hex, or named for ASCII), a JSON `\u` escape (a surrogate pair beyond the BMP), a JSON short
/// escape, `+` for a space. Matched ignoring case.
fn flex(value: &str) -> Option<Vec<Vec<Alt>>> {
    if value.chars().count() > FLEX_MAX {
        return None;
    }
    Some(
        value
            .chars()
            .map(|c| {
                let mut alts = vec![c.to_string()];
                let mut buf = [0u8; 4];
                let utf8 = c.encode_utf8(&mut buf).bytes().collect::<Vec<u8>>();
                alts.push(utf8.iter().map(|b| format!("%{b:02x}")).collect());
                alts.push(utf8.iter().map(|b| format!("%25{b:02x}")).collect());
                if let Some((_, names)) = NAMED_REFS.iter().find(|(n, _)| *n == c) {
                    alts.extend(names.iter().map(|n| format!("&{n}")));
                }
                let mut units = [0u16; 2];
                alts.push(c.encode_utf16(&mut units).iter().map(|u| format!("\\u{u:04x}")).collect());
                let short = match c {
                    '"' => Some("\\\""),
                    '\\' => Some("\\\\"),
                    '/' => Some("\\/"),
                    '\u{8}' => Some("\\b"),
                    '\u{c}' => Some("\\f"),
                    '\n' => Some("\\n"),
                    '\r' => Some("\\r"),
                    '\t' => Some("\\t"),
                    _ => None,
                };
                alts.extend(short.map(str::to_string));
                if c == ' ' {
                    alts.push("+".into());
                }
                let mut alts: Vec<Alt> = alts.into_iter().map(Alt::Lit).collect();
                alts.push(Alt::Dec(c as u32));
                alts.push(Alt::Hex(c as u32));
                alts
            })
            .collect(),
    )
}

/// `alt` at byte `pos` of `text`: the byte offset after it.
fn match_alt(text: &str, pos: usize, alt: &Alt) -> Option<usize> {
    let reference = |prefix: &str, digits: String| -> Option<usize> {
        let b = text.as_bytes();
        let mut i = pos;
        for p in prefix.bytes() {
            if b.get(i).map(|c| c.to_ascii_lowercase()) != Some(p) {
                return None;
            }
            i += 1;
        }
        let mut zeros = 0;
        while zeros < 8 && b.get(i) == Some(&b'0') {
            i += 1;
            zeros += 1;
        }
        for d in digits.bytes() {
            if b.get(i).map(|c| c.to_ascii_lowercase()) != Some(d) {
                return None;
            }
            i += 1;
        }
        // The ";" may be missing (browsers read "&#47k" as "/k"), but then no further digit may
        // follow (review round 4, B4).
        let more = b.get(i).is_some_and(|c| if prefix == "&#x" { c.is_ascii_hexdigit() } else { c.is_ascii_digit() });
        if more {
            return None;
        }
        Some(if b.get(i) == Some(&b';') { i + 1 } else { i })
    };
    match alt {
        Alt::Lit(s) => match_ci(text, pos, s),
        Alt::Dec(code) => reference("&#", code.to_string()),
        Alt::Hex(code) => reference("&#x", format!("{code:x}")),
    }
}

/// One registered value: its literal forms, base64 fragments and mixed-encoding pattern.
#[derive(Debug, Clone)]
struct Entry {
    value: String,
    name: String,
    literals: Vec<String>,
    fragments: Vec<String>,
    flex: Option<Vec<Vec<Alt>>>,
}

impl Entry {
    fn new(name: &str, value: &str) -> Self {
        Entry {
            value: value.to_string(),
            name: name.to_string(),
            literals: forms(value),
            fragments: fragments(value),
            flex: flex(value),
        }
    }
}

/// Values registered after start-up, process-wide: a secret Python reloaded (a rotated
/// `NAME_FILE`, a refreshed token). Every [`Hygiene`] masks these as well as its own, so the
/// list follows rotation (review round 1: a rotated value reached the model raw).
static ROTATED: std::sync::LazyLock<std::sync::RwLock<Vec<Entry>>> = std::sync::LazyLock::new(Default::default);

/// Register `value` under `name` for every app in the process (see [`ROTATED`]).
pub fn register(name: &str, value: &str) {
    let mut h = Hygiene::default();
    h.add(name, value);
    if h.entries.is_empty() {
        return;
    }
    let mut all = ROTATED.write().unwrap_or_else(|p| p.into_inner());
    for e in h.entries {
        if !all.iter().any(|x| x.name == e.name && x.value == e.value) {
            all.push(e);
        }
    }
    all.sort_by_key(|e| std::cmp::Reverse(e.value.len()));
}

/// The declared secret values and the credential patterns, applied to outgoing text.
#[derive(Debug, Default, Clone)]
pub struct Hygiene {
    /// Longest value first.
    entries: Vec<Entry>,
}

impl Hygiene {
    /// Register `value` under `name` (ignored when shorter than [`MIN_REDACT`] or a placeholder).
    pub fn add(&mut self, name: &str, value: &str) {
        // A value holding an invisible character is registered stripped too: clean() strips them
        // first, so that is the form it can find (review round 4, B4).
        let bare = strip_invisible(value).into_owned();
        for v in [value, value.trim(), bare.as_str(), bare.trim()] {
            if v.chars().count() < MIN_REDACT || is_placeholder(v) {
                continue;
            }
            if !self.entries.iter().any(|e| e.name == name && e.value == v) {
                self.entries.push(Entry::new(name, v));
            }
        }
        self.entries.sort_by_key(|e| std::cmp::Reverse(e.value.len()));
    }

    /// The names registered, sorted (never the values).
    pub fn names(&self) -> Vec<String> {
        let mut n: Vec<String> = self.entries.iter().map(|e| e.name.clone()).collect();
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
    /// zero-width characters is whole again when the scrub looks for it). The same rules as the
    /// shared core's `Redactor.scrub`, held to its vectors.
    pub fn clean<'a>(&self, text: &'a str) -> Cow<'a, str> {
        match strip_invisible(text) {
            Cow::Borrowed(t) => self.scrub(t),
            Cow::Owned(t) => Cow::Owned(self.scrub(&t).into_owned()),
        }
    }

    /// Registered values and credential patterns only.
    pub fn scrub<'a>(&self, text: &'a str) -> Cow<'a, str> {
        let rotated = ROTATED.read().unwrap_or_else(|p| p.into_inner());
        let mut out: Cow<'a, str> = Cow::Borrowed(text);
        if (!self.entries.is_empty() || !rotated.is_empty())
            && let Some(masked) = registered(text, self.entries.iter().chain(rotated.iter()))
        {
            out = Cow::Owned(masked);
        }
        drop(rotated);
        if !may_hold_a_credential(&out) {
            return out;
        }
        let s = mask_url_passwords(&out);
        let s = mask_quoted_values(&s);
        let s = mask_after_keys(&s, AUTH_KEYS, Mode::Header);
        let s = mask_bare_schemes(&s);
        let s = mask_after_keys(&s, PARAM_KEYS, Mode::Param);
        if s == *out { out } else { Cow::Owned(s) }
    }

    /// Registered values (and their forms) replaced in raw bytes: a binary resource that holds a
    /// secret (review round 1: blobs were sent as they were).
    pub fn scrub_bytes<'a>(&self, bytes: &'a [u8]) -> Cow<'a, [u8]> {
        let rotated = ROTATED.read().unwrap_or_else(|p| p.into_inner());
        let mut out: Cow<'a, [u8]> = Cow::Borrowed(bytes);
        for entry in self.entries.iter().chain(rotated.iter()) {
            for form in entry.literals.iter().chain(entry.fragments.iter()) {
                let needle = form.as_bytes();
                if needle.is_empty() || out.len() < needle.len() || !out.windows(needle.len()).any(|w| w == needle) {
                    continue;
                }
                let mask = format!("[secret:{}]", entry.name).into_bytes();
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

fn is_b64(c: u8) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, b'+' | b'/' | b'-' | b'_')
}

/// `text` with every registered value replaced by `[secret:NAME]`, in any of its forms
/// (`Redactor._registered`): literal forms; base64 fragments, where the whole encoded run around
/// the fragment is replaced; and, when the text holds `%`, `\` or `+`, the mixed-encoding pattern
/// of values up to [`FLEX_MAX`] characters. Overlapping matches merge into one mask. `None`: none.
fn registered<'e>(text: &str, entries: impl Iterator<Item = &'e Entry>) -> Option<String> {
    let b = text.as_bytes();
    // The mixed-encoding pass only when some escape it can read is present (review round 4, B4: any
    // "%" made cleaning 8x slower): a %XX, a JSON escape, an HTML reference; or "+" for a secret
    // holding a space.
    let escaped = has_escape(text);
    let plus = text.contains('+');
    let blocks = if text.contains('\n') { b64_blocks(text) } else { Vec::new() };
    let mut spans: Vec<(usize, usize, &'e str)> = Vec::new();
    for e in entries {
        for form in &e.literals {
            let mut from = 0;
            while let Some(at) = text[from..].find(form.as_str()) {
                let start = from + at;
                spans.push((start, start + form.len(), &e.name));
                from = start + form.len();
            }
        }
        for fragment in &e.fragments {
            let mut from = 0;
            while let Some(at) = text[from..].find(fragment.as_str()) {
                let (mut start, mut end) = (from + at, from + at + fragment.len());
                while start > 0 && is_b64(b[start - 1]) {
                    start -= 1;
                }
                while end < b.len() && is_b64(b[end]) {
                    end += 1;
                }
                while end < b.len() && b[end] == b'=' {
                    end += 1;
                }
                spans.push((start, end, &e.name));
                from = end;
            }
        }
        if (escaped || (plus && e.value.contains(' '))) && let Some(flex) = &e.flex {
            flex_spans(text, flex, &e.name, &mut spans);
        }
        // MIME/PEM base64 wrapped at 64 or 76 columns: joined, then searched (review round 2, G7).
        for &(start, end) in &blocks {
            let joined: String = text[start..end].chars().filter(|c| !c.is_whitespace()).collect();
            if e.fragments.iter().any(|f| joined.contains(f.as_str())) {
                spans.push((start, end, &e.name));
            }
        }
    }
    if spans.is_empty() {
        return None;
    }
    spans.sort_by(|a, b| a.0.cmp(&b.0).then(b.1.cmp(&a.1)));
    let mut merged: Vec<(usize, usize, &str)> = Vec::new();
    for (start, end, name) in spans {
        match merged.last_mut() {
            Some(last) if start < last.1 => last.1 = last.1.max(end),
            _ => merged.push((start, end, name)),
        }
    }
    // Widened so a mask never splits a JSON escape (review round 4, B4), then merged again.
    let mut safe: Vec<(usize, usize, &str)> = Vec::new();
    for (start, end, name) in merged {
        let (start, end) = escape_safe(text, start, end);
        match safe.last_mut() {
            Some(last) if start < last.1 => last.1 = last.1.max(end),
            _ => safe.push((start, end, name)),
        }
    }
    let mut out = String::with_capacity(text.len());
    let mut last = 0;
    for (start, end, name) in safe {
        let start = start.max(last);
        out.push_str(&text[last..start]);
        out.push_str(&format!("[secret:{name}]"));
        last = end;
    }
    out.push_str(&text[last..]);
    Some(out)
}

/// Runs of line-wrapped base64 (`_B64_BLOCK`): lines of 8 to 128 base64 characters, each
/// followed by at most two blanks and a line break, then a last line of 1 to 128.
fn b64_blocks(text: &str) -> Vec<(usize, usize)> {
    let b = text.as_bytes();
    let is_b64 = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'+' | b'/' | b'=');
    let run = |from: usize| {
        let mut e = from;
        while e < b.len() && is_b64(b[e]) {
            e += 1;
        }
        e
    };
    // The end of a wrapped line at `from` (after its line break), when it is one.
    let wrapped = |from: usize, end: usize| -> Option<usize> {
        if !(8..=128).contains(&(end - from)) {
            return None;
        }
        let mut i = end;
        let mut blanks = 0;
        while blanks < 2 && i < b.len() && (b[i] == b' ' || b[i] == b'\t') {
            i += 1;
            blanks += 1;
        }
        if i < b.len() && b[i] == b'\r' {
            i += 1;
        }
        (i < b.len() && b[i] == b'\n').then_some(i + 1)
    };
    let mut out = Vec::new();
    let mut i = 0;
    while i < b.len() {
        if !is_b64(b[i]) {
            i += 1;
            continue;
        }
        let end = run(i);
        let start = i.max(end.saturating_sub(128));
        let Some(mut next) = wrapped(start, end) else {
            i = end.max(i + 1);
            continue;
        };
        let (mut count, mut prev_end) = (1usize, end);
        loop {
            let e = run(next);
            if e == next {
                // No line follows: the last wrapped line is the final one, if there were two.
                if count >= 2 {
                    out.push((start, prev_end));
                }
                i = prev_end.max(i + 1);
                break;
            }
            if e - next <= 128
                && let Some(after) = wrapped(next, e)
            {
                count += 1;
                prev_end = e;
                next = after;
                continue;
            }
            let stop = e.min(next + 128);
            out.push((start, stop));
            i = stop;
            break;
        }
    }
    out
}

/// Whether `text` holds an escape the mixed-encoding pass can read (`_ESCAPED`): `%XX`, a JSON
/// escape (`\\ \/ \" \b \f \n \r \t \u`), `&#`, or a named reference `&name;`.
fn has_escape(text: &str) -> bool {
    let b = text.as_bytes();
    for i in 0..b.len() {
        match b[i] {
            b'%' if b.len() > i + 2 && b[i + 1].is_ascii_hexdigit() && b[i + 2].is_ascii_hexdigit() => return true,
            b'\\' if b.get(i + 1).is_some_and(|c| b"\\/\"bfnrtu".contains(c)) => return true,
            b'&' => {
                if b.get(i + 1) == Some(&b'#') {
                    return true;
                }
                if b.get(i + 1).is_some_and(|c| c.is_ascii_alphabetic()) {
                    let mut j = i + 2;
                    while j < b.len() && j - i <= 32 && b[j].is_ascii_alphanumeric() {
                        j += 1;
                    }
                    if j - i >= 3 && b.get(j) == Some(&b';') {
                        return true;
                    }
                }
            }
            _ => {}
        }
    }
    false
}

/// Whether the byte at `index` follows an odd run of backslashes (it is escaped).
fn escaped_at(b: &[u8], index: usize) -> bool {
    let mut run = 0;
    while index > run && b[index - run - 1] == b'\\' {
        run += 1;
    }
    run % 2 == 1
}

/// Widen a mask so it never splits a JSON escape (`_escape_safe`): one that starts on an escaped
/// character takes its backslash, one that starts or ends inside `\uXXXX` takes the whole escape,
/// and one that ends on a lone backslash takes the character it escapes.
fn escape_safe(text: &str, mut start: usize, mut end: usize) -> (usize, usize) {
    let b = text.as_bytes();
    let hex = |from: usize, to: usize| from <= to && b[from..to].iter().all(u8::is_ascii_hexdigit);
    let mut inside = false;
    for back in 2..6 {
        if start >= back {
            let j = start - back;
            if b[j] == b'\\' && b.get(j + 1) == Some(&b'u') && !escaped_at(b, j) && hex(j + 2, start) {
                start = j;
                inside = true;
                break;
            }
        }
    }
    if !inside && start > 0 && escaped_at(b, start) {
        start -= 1;
    }
    if end < b.len() && escaped_at(b, end) {
        end += if b[end] == b'u' { 5 } else { text[end..].chars().next().map_or(1, char::len_utf8) };
    } else {
        for back in 2..6 {
            if end >= back {
                let j = end - back;
                if b[j] == b'\\' && b.get(j + 1) == Some(&b'u') && !escaped_at(b, j) && end < j + 6 && hex(j + 2, end) {
                    end = j + 6;
                    break;
                }
            }
        }
    }
    let mut end = end.min(b.len());
    while !text.is_char_boundary(end) {
        end += 1;
    }
    (start, end)
}

/// Every non-overlapping match of a value's mixed-encoding pattern, leftmost first.
fn flex_spans<'e>(text: &str, flex: &[Vec<Alt>], name: &'e str, spans: &mut Vec<(usize, usize, &'e str)>) {
    let Some(first) = flex.first() else { return };
    // Where a match can start: an ASCII byte table (both cases), the non-ASCII first characters,
    // and "&" only where an HTML reference actually begins ("&#" or "&name;"), so text full of
    // "&" does not make every one a candidate (review round 4 follow-up: 10x slower).
    let mut ascii = [false; 128];
    let mut wide: Vec<char> = Vec::new();
    let mut amp = false;
    for alt in first {
        let c = match alt {
            Alt::Lit(s) => s.chars().next(),
            Alt::Dec(_) | Alt::Hex(_) => Some('&'),
        };
        match c {
            Some('&') => amp = true,
            Some(c) if c.is_ascii() => {
                ascii[c.to_ascii_lowercase() as usize] = true;
                ascii[c.to_ascii_uppercase() as usize] = true;
            }
            Some(c) => wide.push(c),
            None => {}
        }
    }
    let b = text.as_bytes();
    let reference_at = |i: usize| -> bool {
        match b.get(i + 1) {
            Some(b'#') => true,
            Some(c) if c.is_ascii_alphabetic() => {
                let mut j = i + 2;
                while j < b.len() && j - i <= 32 && b[j].is_ascii_alphanumeric() {
                    j += 1;
                }
                b.get(j) == Some(&b';')
            }
            _ => false,
        }
    };
    let mut i = 0;
    while i < b.len() {
        let c = b[i];
        let candidate = if c < 0x80 {
            ascii[c as usize] || (c == b'&' && amp && reference_at(i))
        } else {
            !wide.is_empty() && text[i..].chars().next().is_some_and(|ch| wide.iter().any(|w| same_ci(*w, ch)))
        };
        if candidate && let Some(end) = flex_match(text, i, flex) {
            spans.push((i, end, name));
            i = end;
            continue;
        }
        i += if c < 0x80 { 1 } else { text[i..].chars().next().map_or(1, char::len_utf8) };
    }
}

/// The furthest end of a match of `flex` at `start`: every way through, as a set of positions.
fn flex_match(text: &str, start: usize, flex: &[Vec<Alt>]) -> Option<usize> {
    let mut positions = vec![start];
    for alts in flex {
        let mut next: Vec<usize> = Vec::new();
        for &p in &positions {
            for alt in alts {
                if let Some(end) = match_alt(text, p, alt)
                    && !next.contains(&end)
                {
                    next.push(end);
                }
            }
        }
        if next.is_empty() {
            return None;
        }
        positions = next;
    }
    positions.into_iter().max().filter(|&end| end > start)
}

fn same_ci(a: char, b: char) -> bool {
    a == b || a.to_lowercase().eq(b.to_lowercase())
}

/// `alt` at byte `pos` of `text`, ignoring case: the byte offset after it.
fn match_ci(text: &str, pos: usize, alt: &str) -> Option<usize> {
    let rest = &text[pos..];
    let mut chars = rest.char_indices();
    for a in alt.chars() {
        let (_, t) = chars.next()?;
        if !same_ci(a, t) {
            return None;
        }
    }
    Some(pos + chars.next().map(|(i, _)| i).unwrap_or(rest.len()))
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

/// A cheap pre-check: no pattern can match text without one of these (case-insensitive).
fn may_hold_a_credential(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    ["://", "auth", "bearer", "basic", "key", "token", "secret", "pass", "pwd", "sig"].iter().any(|n| lower.contains(n))
}

fn is_word(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

/// `scheme://user:PASSWORD@` -> `scheme://user:[redacted]@` (`_CREDENTIAL_URL`: neither part
/// holds `/`, a quote or a backslash, so a scan from one "://" stops at the next and a mask never
/// splits a JSON string).
fn mask_url_passwords(text: &str) -> String {
    let b = text.as_bytes();
    let stop = |c: u8| c.is_ascii_whitespace() || matches!(c, b'"' | b'\\');
    let mut out = String::with_capacity(text.len());
    let mut copied = 0;
    let mut i = 0;
    while let Some(off) = text[i..].find("://") {
        let start = i + off + 3;
        let mut j = start;
        while j < b.len() && !matches!(b[j], b':' | b'/' | b'@') && !stop(b[j]) {
            j += 1;
        }
        if j < b.len() && b[j] == b':' {
            let pw = j + 1;
            let mut k = pw;
            while k < b.len() && !matches!(b[k], b'@' | b'/') && !stop(b[k]) {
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
    /// `Authorization: [scheme ]value`; the value ends at whitespace or `,;"'}\`.
    Header,
    /// `key=value` / `key: value`; the value ends at whitespace or `&#"',;}\`.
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

/// `null`, `true` or `false` as a whole word: a JSON literal, not a credential.
fn json_literal(rest: &[u8]) -> bool {
    ["null", "true", "false"]
        .iter()
        .any(|w| starts_with_ci(rest, w) && rest.get(w.len()).is_none_or(|&c| !is_word(c)))
}

/// Mask the value after any of `keys` (`_AUTH_HEADER` / `_SECRET_PARAM`): the key, an optional
/// quote, `:` or `=`, an optional quote (and, for a header, an optional scheme word), then the
/// value. A bare JSON value (`"sig": 12`) is masked as a JSON string; a JSON literal
/// (`null`, `true`, `false`), array or object is left alone, so masking JSON leaves JSON.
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
        let key_quote = (j < b.len() && (b[j] == b'"' || b[j] == b'\'')).then(|| b[j]);
        if key_quote.is_some() {
            j += 1;
        }
        j = skip_spaces(b, j, 64);
        if j >= b.len() || !(b[j] == b':' || b[j] == b'=') {
            i += 1;
            continue;
        }
        let separator = b[j];
        j = skip_spaces(b, j + 1, 64);
        let open_quote = j < b.len() && (b[j] == b'"' || b[j] == b'\'');
        if open_quote {
            j += 1;
        }
        let value_start = j;
        let mut scheme = None;
        if mode == Mode::Header
            && let Some(s) = SCHEMES.iter().find(|s| starts_with_ci(&b[j..], s))
        {
            let after = j + s.len();
            let spaced = skip_spaces(b, after, 64);
            if spaced > after && spaced < b.len() && !is_value_end(b[spaced], mode) {
                scheme = Some(&text[j..after]);
                j = spaced;
            }
        }
        if already_masked(&b[j..]) || json_literal(&b[j..]) {
            i = j.max(i + 1);
            continue;
        }
        let mut k = j;
        while k < b.len() && !is_value_end(b[k], mode) {
            k += 1;
        }
        while !text.is_char_boundary(k) {
            k -= 1;
        }
        if k == j {
            i += 1;
            continue;
        }
        let bare_json = !open_quote && key_quote == Some(b'"') && separator == b':';
        if bare_json && matches!(b[value_start], b'[' | b'{') {
            i = k; // an array or object: its own strings are scanned
            continue;
        }
        if bare_json {
            out.push_str(&text[copied..value_start]);
            out.push('"');
            if let Some(s) = scheme {
                out.push_str(s);
                out.push(' ');
            }
            out.push_str(MASK);
            out.push('"');
        } else {
            out.push_str(&text[copied..j]);
            out.push_str(MASK);
        }
        copied = k;
        i = k;
    }
    out.push_str(&text[copied..]);
    out
}

fn is_value_end(c: u8, mode: Mode) -> bool {
    c.is_ascii_whitespace()
        || c == b'\\'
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
        let j = skip_spaces(b, after, 64);
        let mut k = j;
        while k < b.len() && (b[k].is_ascii_alphanumeric() || b"._~+/=:-".contains(&b[k])) {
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

/// `"KEY": "..."` in JSON text, for every credential key and `authorization`
/// (`_QUOTED_PASSWORD`): the string is read escape by escape, so `\"` inside it does not end it.
fn mask_quoted_values(text: &str) -> String {
    let b = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut copied = 0;
    let mut i = 0;
    while i < b.len() {
        if b[i] != b'"' {
            i += 1;
            continue;
        }
        let key = PARAM_KEYS
            .iter()
            .chain(AUTH_KEYS)
            .find(|k| starts_with_ci(&b[i + 1..], k) && b.get(i + 1 + k.len()) == Some(&b'"'));
        let Some(key) = key else {
            i += 1;
            continue;
        };
        let mut j = skip_spaces(b, i + 2 + key.len(), 64);
        if j >= b.len() || b[j] != b':' {
            i += 1;
            continue;
        }
        j = skip_spaces(b, j + 1, 64);
        if j >= b.len() || b[j] != b'"' {
            i += 1;
            continue;
        }
        let v = j + 1;
        let mut k = v;
        while k < b.len() && b[k] != b'"' {
            k += if b[k] == b'\\' { 2 } else { 1 };
        }
        if k >= b.len() {
            i += 1;
            continue;
        }
        let inner = &text[v..k];
        let masked_already = inner == MASK
            || inner.strip_prefix("[secret:").and_then(|r| r.strip_suffix(']')).is_some_and(|n| {
                (1..=128).contains(&n.len()) && n.bytes().all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
            });
        if masked_already {
            i = k + 1;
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

/// The canonical invisible set (review round 1 D1, round 2 G2), inclusive code point ranges, the
/// same as the shared vectors' `invisible_ranges.ranges` (a test holds them equal): every
/// Default_Ignorable_Code_Point of Unicode's DerivedCoreProperties.txt, every Cf, U+13430-1345F
/// and U+FFF9-FFFB. U+2028/2029 and U+2800 are kept.
pub const INVISIBLE_RANGES: &[(u32, u32)] = &[
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x0600, 0x0605), (0x061C, 0x061C), (0x06DD, 0x06DD), (0x070F, 0x070F),
    (0x0890, 0x0891), (0x08E2, 0x08E2), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200C),
    (0x200E, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFFB), (0x110BD, 0x110BD), (0x110CD, 0x110CD), (0x13430, 0x1345F),
    (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
];
/// C0/C1 controls stripped too (newline and tab are kept): `invisible_ranges.controls`.
pub const CONTROL_RANGES: &[(u32, u32)] = &[(0x00, 0x08), (0x0B, 0x1F), (0x7F, 0x9F)];
/// Where a zero-width joiner may stand between two code points: `invisible_ranges.zwj_emoji_ranges`.
pub const EMOJI_RANGES: &[(u32, u32)] = &[(0x2300, 0x23FF), (0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x1F000, 0x1FAFF)];

fn in_ranges(cp: u32, ranges: &[(u32, u32)]) -> bool {
    ranges.iter().any(|&(lo, hi)| (lo..=hi).contains(&cp))
}

fn emoji_like(c: char) -> bool {
    in_ranges(c as u32, EMOJI_RANGES)
}

fn invisible(c: char) -> bool {
    let cp = c as u32;
    in_ranges(cp, CONTROL_RANGES) || in_ranges(cp, INVISIBLE_RANGES)
}

/// `text` without characters a reader can't see but a model reads ([`INVISIBLE_RANGES`] and
/// C0/C1 controls except newline and tab). A zero-width joiner survives only alone between two
/// emoji code points (after the rest is removed), where it builds one picture; a run of two or
/// more goes whole.
pub fn strip_invisible(text: &str) -> Cow<'_, str> {
    if text.bytes().all(|b| (0x20..0x7F).contains(&b) || b == b'\n' || b == b'\t') {
        return Cow::Borrowed(text);
    }
    if !text.chars().any(|c| invisible(c) || c == '\u{200D}') {
        return Cow::Borrowed(text);
    }
    let kept: Vec<char> = text.chars().filter(|&c| !invisible(c)).collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < kept.len() {
        let c = kept[i];
        if c != '\u{200D}' {
            out.push(c);
            i += 1;
            continue;
        }
        let mut j = i;
        while j < kept.len() && kept[j] == '\u{200D}' {
            j += 1;
        }
        let alone = j - i == 1;
        let before = i.checked_sub(1).map(|k| kept[k]);
        let after = kept.get(j).copied();
        if alone && before.is_some_and(emoji_like) && after.is_some_and(emoji_like) {
            out.push(c);
        }
        i = j;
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
            let shown = h.clean(text);
            for absent in case["absent"].as_array().expect("absent") {
                assert!(!shown.contains(absent.as_str().unwrap()), "{absent} survived in {shown:?}");
            }
            for present in case.get("present").and_then(|p| p.as_array()).into_iter().flatten() {
                assert!(shown.contains(present.as_str().unwrap()), "{present} missing from {shown:?}");
            }
            if case.get("json_valid").and_then(|v| v.as_bool()) == Some(true) {
                assert!(serde_json::from_str::<Value>(&shown).is_ok(), "masking broke the JSON: {shown:?}");
            }
            assert_eq!(h.clean(&shown), shown, "cleaning twice changed {shown:?}");
        }
    }

    #[test]
    fn the_shared_timing_and_long_secret_vectors_hold() {
        // redaction_time: linear on adversarial input (a debug build gets ten times the budget).
        let v = vectors();
        let budget = v["redaction_time"]["max_seconds"].as_f64().unwrap() * if cfg!(debug_assertions) { 10.0 } else { 1.0 };
        let mut h = Hygiene::default();
        h.add("X", "registered-secret-0123456789");
        for case in v["redaction_time"]["cases"].as_array().unwrap() {
            let unit = format!("{}{}", case["unit"].as_str().unwrap(),
                               " ".repeat(case.get("pad").and_then(|p| p.as_u64()).unwrap_or(0) as usize));
            let mut text = unit.repeat(case["times"].as_u64().unwrap() as usize);
            text.push_str(case.get("suffix").and_then(|s| s.as_str()).unwrap_or(""));
            // A case may carry a tighter bound (review round 3, H3: wrapped base64 must be linear).
            let limit = case.get("max_seconds").and_then(|m| m.as_f64())
                .map(|m| m * if cfg!(debug_assertions) { 10.0 } else { 1.0 })
                .unwrap_or(budget);
            let started = std::time::Instant::now();
            let _ = h.clean(&text);
            assert!(started.elapsed().as_secs_f64() < limit, "{:?} x{}: {:?}", case["unit"], case["times"], started.elapsed());
        }
        // redaction_long: a long secret is masked whole.
        for case in v["redaction_long"]["cases"].as_array().unwrap() {
            let c = case["char"].as_str().unwrap();
            let secret = c.repeat(case["length"].as_u64().unwrap() as usize);
            let text = format!("{}{secret}{}", case["prefix"].as_str().unwrap(), case["suffix"].as_str().unwrap());
            let shown = Hygiene::default().clean(&text).into_owned();
            if case.get("user").is_some() {
                assert!(!shown.contains("pw12345"), "{}", &shown[..shown.len().min(200)]);
            } else {
                assert!(!shown.contains(&c.repeat(16)), "{}", &shown[..shown.len().min(200)]);
            }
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
    fn the_invisible_ranges_are_the_shared_vectors() {
        let v = vectors();
        let ranges = |key: &str| -> Vec<(u32, u32)> {
            v["invisible_ranges"][key].as_array().unwrap().iter()
                .map(|r| (r[0].as_u64().unwrap() as u32, r[1].as_u64().unwrap() as u32)).collect()
        };
        assert_eq!(ranges("ranges"), INVISIBLE_RANGES.to_vec());
        assert_eq!(ranges("controls"), CONTROL_RANGES.to_vec());
        assert_eq!(ranges("zwj_emoji_ranges"), EMOJI_RANGES.to_vec());
        // Every character of the set goes, alone and between letters.
        for &(lo, hi) in INVISIBLE_RANGES {
            for cp in lo..=hi {
                if let Some(c) = char::from_u32(cp) {
                    assert_eq!(strip_invisible(&format!("a{c}b")), "ab", "U+{cp:04X}");
                }
            }
        }
        // A ZWJ alone between emoji stays; a run of them, or one beside a letter, goes.
        assert_eq!(strip_invisible("\u{1F600}\u{200D}\u{1F600}"), "\u{1F600}\u{200D}\u{1F600}");
        assert_eq!(strip_invisible("\u{1F600}\u{200D}\u{200D}\u{1F600}"), "\u{1F600}\u{1F600}");
        assert_eq!(strip_invisible("a\u{200D}\u{1F600}"), "a\u{1F600}");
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
    fn wrapped_base64_html_references_and_double_percent_are_masked() {
        // Review round 2 (G7), beside the shared vectors: a 76-column MIME body whose last line
        // is a full one, decimal/hex/named references, and %25XX.
        use base64::Engine as _;
        let v = "sk-live-Q7f3Kp9Zt2Wm8Xv4";
        let mut h = Hygiene::default();
        h.add("T", v);
        let encoded = base64::engine::general_purpose::STANDARD.encode(format!("{}{v}{}", "A".repeat(40), "B".repeat(40)));
        let wrapped: Vec<&str> = encoded.as_bytes().chunks(76).map(|c| std::str::from_utf8(c).unwrap()).collect();
        let mime = format!("Content-Transfer-Encoding: base64\n\n{}\n\n-- end", wrapped.join("\n"));
        let out = h.clean(&mime);
        assert!(out.contains("[secret:T]") && !wrapped.iter().any(|line| out.contains(line)), "{out}");
        let html: String = v.chars().map(|c| format!("&#{};", c as u32)).collect();
        let hex: String = v.chars().map(|c| format!("&#x{:X};", c as u32)).collect();
        let colon = "sk:live".to_string();
        let mut c = Hygiene::default();
        c.add("C", &format!("{colon}-Q7f3Kp9Zt2"));
        assert!(c.clean("x sk&colon;live-Q7f3Kp9Zt2 y").contains("[secret:C]"), "a named reference");
        for leak in [html, hex, v.replace('-', "%252D"), v.replacen('-', "&#x2d;", 1)] {
            let text = format!("value {leak} end");
            let out = h.clean(&text).into_owned();
            assert!(out.contains("[secret:T]"), "{leak} -> {out}");
        }
        assert_eq!(b64_blocks("QUFBQUFBQUFB\nQkJCQkJCQkJC\n!"), vec![(0, 25)], "the last full line is the final one");
    }

    #[test]
    fn text_full_of_ampersands_is_cleaned_at_plain_speed() {
        // Review round 4 follow-up: with one escape anywhere, every "&" was a candidate start for
        // the HTML-reference forms (10x slower). Only "&#" and "&name;" are now.
        let mut h = Hygiene::default();
        h.add("X", "registered-secret-0123456789");
        let time = |text: &str| {
            let t = std::time::Instant::now();
            let _ = h.clean(text);
            t.elapsed()
        };
        let plain = time(&"x".repeat(400_000));
        let amps = time(&format!("{}%41", "&".repeat(400_000)));
        let words = time(&format!("{}%41", "a&b ".repeat(100_000)));
        let bound = plain * 3 + std::time::Duration::from_millis(40);
        assert!(amps < bound && words < bound, "plain {plain:?}, &: {amps:?}, a&b: {words:?}");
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
        let hostile = "://".repeat(333_334);
        let started = std::time::Instant::now();
        let _ = h.clean(&hostile);
        let budget = std::time::Duration::from_secs(if cfg!(debug_assertions) { 5 } else { 1 });
        assert!(started.elapsed() < budget, "{:?}", started.elapsed());
        assert_eq!(h.clean("https://user:pw/x@host/"), "https://user:pw/x@host/", "a / ends the password");
        assert_eq!(h.clean("https://user:hunter2@host/"), "https://user:[redacted]@host/");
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
