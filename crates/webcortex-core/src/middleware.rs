//! Cross-cutting request concerns: CORS, security headers, rate limiting.
//!
//! All three are declared in the manifest rather than assembled by the
//! application author. A framework that makes security opt-in ships insecure
//! applications, so the defaults here are the safe ones and relaxing them is the
//! thing that takes a line of configuration.

use crate::manifest::{CorsConfig, RateLimitConfig, SecurityHeaders};
use std::collections::{BTreeMap, HashMap};
use std::sync::Mutex;
use std::time::{Duration, Instant};

// ---------------------------------------------------------------------------
// Rate limiting
// ---------------------------------------------------------------------------

/// A sharded token-bucket limiter keyed by principal (falling back to client IP).
///
/// Sharded because a single mutex over one map is a contention point at exactly
/// the moment you need the limiter most — when you are being flooded.
pub struct RateLimiter {
    shards: Vec<Mutex<Shard>>,
    capacity: f64,
    refill_per_sec: f64,
    /// Buckets idle longer than this are evicted, so an attacker rotating keys
    /// cannot grow the map without bound.
    idle_eviction: Duration,
}

#[derive(Default)]
struct Shard {
    buckets: HashMap<String, Bucket>,
    /// When idle buckets were last evicted from this shard.
    swept: Option<Instant>,
}

#[derive(Debug, Clone, Copy)]
struct Bucket {
    tokens: f64,
    last: Instant,
}

pub struct RateDecision {
    pub allowed: bool,
    pub limit: u32,
    pub remaining: u32,
    pub retry_after_secs: u64,
}

const SHARDS: usize = 16;
/// The longest a shard goes between evictions of idle buckets.
const SWEEP_EVERY: Duration = Duration::from_secs(1);

impl RateLimiter {
    pub fn new(cfg: &RateLimitConfig) -> Self {
        let mut shards = Vec::with_capacity(SHARDS);
        for _ in 0..SHARDS {
            shards.push(Mutex::new(Shard::default()));
        }
        Self {
            shards,
            capacity: cfg.burst.max(1) as f64,
            refill_per_sec: cfg.per_second.max(0.001),
            idle_eviction: Duration::from_secs(cfg.idle_eviction_secs),
        }
    }

    fn shard_for(&self, key: &str) -> &Mutex<Shard> {
        // FNV-1a; cheap and good enough to spread keys across shards.
        let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
        for b in key.as_bytes() {
            hash ^= *b as u64;
            hash = hash.wrapping_mul(0x1000_0000_01b3);
        }
        &self.shards[(hash as usize) % self.shards.len()]
    }

    pub fn check(&self, key: &str) -> RateDecision {
        let now = Instant::now();
        let shard = self.shard_for(key);
        let mut shard = match shard.lock() {
            Ok(m) => m,
            // A poisoned lock must not become an outage; fail open on the
            // limiter rather than 500 every request behind it.
            Err(poisoned) => poisoned.into_inner(),
        };

        // Evict idle buckets at most once per sweep interval, not on every
        // check: 2.5.3 walked the whole shard on every request, so a flood
        // from many addresses (an IPv6 /64 is 2^64 of them) made each check
        // O(keys) — quadratic work under exactly the load the limiter exists for.
        let interval = self.idle_eviction.min(SWEEP_EVERY);
        if shard.swept.is_none_or(|at| now.duration_since(at) >= interval) {
            let idle = self.idle_eviction;
            shard.buckets.retain(|_, b| now.duration_since(b.last) < idle);
            shard.swept = Some(now);
        }

        let idle = self.idle_eviction;
        let bucket = shard.buckets.entry(key.to_string()).or_insert(Bucket {
            tokens: self.capacity,
            last: now,
        });

        // A bucket idle past the eviction age is as good as new, whether or
        // not a sweep has removed it yet.
        if now.duration_since(bucket.last) >= idle {
            bucket.tokens = self.capacity;
        }
        let elapsed = now.duration_since(bucket.last).as_secs_f64();
        bucket.tokens = (bucket.tokens + elapsed * self.refill_per_sec).min(self.capacity);
        bucket.last = now;

        if bucket.tokens >= 1.0 {
            bucket.tokens -= 1.0;
            RateDecision {
                allowed: true,
                limit: self.capacity as u32,
                remaining: bucket.tokens as u32,
                retry_after_secs: 0,
            }
        } else {
            let deficit = 1.0 - bucket.tokens;
            RateDecision {
                allowed: false,
                limit: self.capacity as u32,
                remaining: 0,
                retry_after_secs: (deficit / self.refill_per_sec).ceil() as u64,
            }
        }
    }
}

// ---------------------------------------------------------------------------
// CORS
// ---------------------------------------------------------------------------

pub struct Cors {
    cfg: CorsConfig,
}

impl Cors {
    pub fn new(cfg: CorsConfig) -> Self {
        Self { cfg }
    }

    fn origin_allowed(&self, origin: &str) -> bool {
        // `*` with credentials is forbidden by the CORS spec and is a common
        // way to accidentally expose an authenticated API to every site on the
        // internet. Rejected at boot in `CorsConfig::validate`, not here.
        self.cfg.allow_origins.iter().any(|o| o == "*" || o == origin)
    }

    /// Headers to attach to a normal (non-preflight) response.
    pub fn headers_for(&self, request_origin: Option<&str>) -> Vec<(String, String)> {
        let Some(origin) = request_origin else {
            return Vec::new();
        };
        if !self.origin_allowed(origin) {
            return Vec::new();
        }

        let mut out = Vec::new();
        // Echo the concrete origin rather than `*` whenever credentials are in
        // play, and always `Vary` so caches do not serve one origin's response
        // to another.
        if self.cfg.allow_credentials {
            out.push(("access-control-allow-origin".into(), origin.to_string()));
            out.push(("access-control-allow-credentials".into(), "true".into()));
        } else if self.cfg.allow_origins.iter().any(|o| o == "*") {
            out.push(("access-control-allow-origin".into(), "*".into()));
        } else {
            out.push(("access-control-allow-origin".into(), origin.to_string()));
        }
        out.push(("vary".into(), "Origin".into()));

        if !self.cfg.expose_headers.is_empty() {
            out.push((
                "access-control-expose-headers".into(),
                self.cfg.expose_headers.join(", "),
            ));
        }
        out
    }

    /// Full preflight response, or `None` if this isn't a preflight we allow.
    pub fn preflight(&self, origin: Option<&str>) -> Option<Vec<(String, String)>> {
        let origin = origin?;
        if !self.origin_allowed(origin) {
            return None;
        }
        let mut out = self.headers_for(Some(origin));
        out.push((
            "access-control-allow-methods".into(),
            self.cfg.allow_methods.join(", "),
        ));
        out.push((
            "access-control-allow-headers".into(),
            self.cfg.allow_headers.join(", "),
        ));
        out.push(("access-control-max-age".into(), self.cfg.max_age_secs.to_string()));
        Some(out)
    }
}

// ---------------------------------------------------------------------------
// Cross-origin request protection
// ---------------------------------------------------------------------------

/// Whether a state-changing request (or a WebSocket upgrade) may proceed,
/// judged by where a browser says it came from.
///
/// CORS only stops a hostile page *reading* a response. A "simple" POST — a
/// form, or `fetch` with a `text/plain` body — is still sent, and a WebSocket
/// is not subject to CORS at all. Against an app on localhost or a LAN with
/// anonymous scopes, that let any web page the operator visited call tools,
/// release the e-stop or watch a camera stream. So a request a browser marks
/// as cross-origin is refused unless its origin is one CORS already trusts.
///
/// The same rules as Go's `CrossOriginProtection`: `Sec-Fetch-Site` decides
/// when present; otherwise an `Origin` must match `Host`; a request carrying
/// neither header did not come from a browser page and is allowed, so API
/// clients, devices and `curl` are unaffected.
pub fn cross_origin_allowed(
    headers: &BTreeMap<String, String>,
    host: Option<&str>,
    cors: &CorsConfig,
) -> bool {
    let origin = headers.get("origin").map(String::as_str);
    let trusted = |o: &str| cors.enabled && cors.allow_origins.iter().any(|a| a == "*" || a == o);
    match headers.get("sec-fetch-site").map(|s| s.trim().to_ascii_lowercase()) {
        Some(site) if site == "same-origin" || site == "none" => return true,
        Some(_) => return origin.is_some_and(trusted),
        None => {}
    }
    let Some(origin) = origin else { return true };
    if trusted(origin) {
        return true;
    }
    // Same origin: the Origin's authority is exactly the Host the browser used.
    match (origin.split_once("://"), host) {
        (Some((_, authority)), Some(host)) => authority.eq_ignore_ascii_case(host.trim()),
        _ => false,
    }
}

// ---------------------------------------------------------------------------
// Host check (DNS rebinding)
// ---------------------------------------------------------------------------

/// Whether the request's `Host` names this machine: `localhost`, a loopback
/// IP literal (`127.0.0.1`, `[::1]`), or one of `allowed` (lower-case names).
/// The port is ignored; the comparison is case-insensitive and exact, so
/// `localhost.evil.example`, `localhost.` and `user@localhost` are refused, as
/// are a missing Host (HTTP/1.0) and a repeated one (joined with a comma).
///
/// A page served from a name the attacker controls, rebound to 127.0.0.1,
/// sends that name: the Origin check alone does not stop it (the page is
/// "same-origin" with itself). This is the check that does. Applied by the
/// server to a loopback bind of a tool server (`tools_only`) or of an app
/// that sets `allowed_hosts`.
pub fn host_allowed(headers: &BTreeMap<String, String>, allowed: &[String]) -> bool {
    let Some(raw) = headers.get("host") else { return false };
    let raw = raw.trim();
    if raw.is_empty() || raw.len() > 255 || raw.chars().any(|c| c == ',' || c == '@' || c.is_whitespace() || c.is_control()) {
        return false;
    }
    let name = if raw.starts_with('[') {
        let Some(end) = raw.find(']') else { return false };
        let rest = &raw[end + 1..];
        if !(rest.is_empty() || (rest.starts_with(':') && rest[1..].bytes().all(|b| b.is_ascii_digit()))) {
            return false;
        }
        &raw[..=end]
    } else {
        match raw.rsplit_once(':') {
            Some((host, port)) if !port.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) => host,
            Some(_) => return false,
            None => raw,
        }
    };
    let name = name.to_ascii_lowercase();
    if name == "localhost" || allowed.iter().any(|a| a.eq_ignore_ascii_case(&name)) {
        return true;
    }
    let literal = name.strip_prefix('[').and_then(|n| n.strip_suffix(']')).unwrap_or(&name);
    match literal.parse::<std::net::IpAddr>() {
        // A canonical literal only ("127.0.0.1", not "0x7f.1" or "2130706433").
        Ok(ip) => ip.is_loopback() && (name.starts_with('[') == ip.is_ipv6()),
        Err(_) => false,
    }
}

/// The address a listen host names: an IP literal, bracketed or not
/// (`::1`, `[::1]`, `127.0.0.1`), or `localhost` (127.0.0.1). Anything else is
/// `None`: the server binds addresses, not names it would have to resolve.
pub fn listen_ip(host: &str) -> Option<std::net::IpAddr> {
    let host = host.trim();
    if host.eq_ignore_ascii_case("localhost") {
        return Some(std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST));
    }
    let literal = host.strip_prefix('[').and_then(|h| h.strip_suffix(']')).unwrap_or(host);
    literal.parse().ok()
}

/// Whether a listen host is this machine only. `[::1]`, `::1`, `localhost`
/// and any 127.0.0.0/8 literal are; a name or an unparsable value is not
/// (2.11: "[::1]" was not, which turned the Host check off).
pub fn is_loopback_host(host: &str) -> bool {
    listen_ip(host).is_some_and(|ip| ip.is_loopback())
}

// ---------------------------------------------------------------------------
// Security headers
// ---------------------------------------------------------------------------

/// Headers applied to every response unless explicitly disabled.
pub fn security_headers(cfg: &SecurityHeaders, is_https: bool) -> Vec<(String, String)> {
    if !cfg.enabled {
        return Vec::new();
    }
    let mut out = vec![
        ("x-content-type-options".into(), "nosniff".into()),
        ("x-frame-options".into(), cfg.frame_options.clone()),
        ("referrer-policy".into(), cfg.referrer_policy.clone()),
        (
            "cross-origin-opener-policy".into(),
            "same-origin".to_string(),
        ),
    ];
    if let Some(csp) = &cfg.content_security_policy {
        out.push(("content-security-policy".into(), csp.clone()));
    }
    // HSTS over plaintext would be ignored by browsers and is a footgun in
    // local development, so it is emitted only on TLS.
    if is_https && cfg.hsts_max_age_secs > 0 {
        out.push((
            "strict-transport-security".into(),
            format!("max-age={}; includeSubDomains", cfg.hsts_max_age_secs),
        ));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn limiter(per_second: f64, burst: u32) -> RateLimiter {
        RateLimiter::new(&RateLimitConfig {
            enabled: true,
            per_second,
            burst,
            idle_eviction_secs: 300,
        })
    }

    #[test]
    fn burst_is_allowed_then_refused() {
        let rl = limiter(1.0, 3);
        for i in 0..3 {
            assert!(rl.check("k").allowed, "request {i} should be allowed");
        }
        let d = rl.check("k");
        assert!(!d.allowed);
        assert!(d.retry_after_secs >= 1);
    }

    #[test]
    fn buckets_are_isolated_per_key() {
        let rl = limiter(1.0, 1);
        assert!(rl.check("a").allowed);
        assert!(!rl.check("a").allowed);
        assert!(rl.check("b").allowed, "one key must not exhaust another");
    }

    #[test]
    fn idle_buckets_are_evicted() {
        let rl = RateLimiter::new(&RateLimitConfig {
            enabled: true,
            per_second: 1.0,
            burst: 1,
            idle_eviction_secs: 0,
        });
        for i in 0..2000 {
            assert!(rl.check(&format!("ip:{i}")).allowed);
        }
        // Eviction age 0: every bucket is idle at once; the next sweep empties
        // the shard rather than the map growing with every key ever seen.
        assert!(rl.check("ip:fresh").allowed);
        let held: usize = rl.shards.iter().map(|s| s.lock().unwrap().buckets.len()).sum();
        assert!(held < 2000, "idle buckets were never evicted ({held} held)");
    }

    #[test]
    fn the_limit_holds_exactly_under_concurrency() {
        let rl = std::sync::Arc::new(limiter(0.001, 50));
        let allowed = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let threads: Vec<_> = (0..8)
            .map(|_| {
                let (rl, allowed) = (rl.clone(), allowed.clone());
                std::thread::spawn(move || {
                    for _ in 0..100 {
                        if rl.check("shared").allowed {
                            allowed.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        }
                    }
                })
            })
            .collect();
        for t in threads {
            t.join().unwrap();
        }
        assert_eq!(allowed.load(std::sync::atomic::Ordering::Relaxed), 50);
    }

    #[test]
    fn tokens_refill_over_time() {
        let rl = limiter(1000.0, 1);
        assert!(rl.check("k").allowed);
        assert!(!rl.check("k").allowed);
        std::thread::sleep(Duration::from_millis(5));
        assert!(rl.check("k").allowed, "bucket should have refilled");
    }

    fn cors(origins: &[&str], credentials: bool) -> Cors {
        Cors::new(CorsConfig {
            enabled: true,
            allow_origins: origins.iter().map(|s| s.to_string()).collect(),
            allow_credentials: credentials,
            ..CorsConfig::default()
        })
    }

    #[test]
    fn disallowed_origin_gets_no_cors_headers() {
        let c = cors(&["https://good.test"], false);
        assert!(c.headers_for(Some("https://evil.test")).is_empty());
        assert!(c.preflight(Some("https://evil.test")).is_none());
    }

    #[test]
    fn allowed_origin_is_echoed_and_varied() {
        let c = cors(&["https://good.test"], false);
        let h = c.headers_for(Some("https://good.test"));
        assert!(h.contains(&("access-control-allow-origin".into(), "https://good.test".into())));
        assert!(h.iter().any(|(k, v)| k == "vary" && v == "Origin"));
    }

    #[test]
    fn credentialed_cors_never_answers_with_a_wildcard() {
        let c = cors(&["*"], true);
        let h = c.headers_for(Some("https://any.test"));
        let origin = h.iter().find(|(k, _)| k == "access-control-allow-origin").unwrap();
        assert_eq!(origin.1, "https://any.test", "must echo, never '*', with credentials");
    }

    fn hdrs(pairs: &[(&str, &str)]) -> BTreeMap<String, String> {
        pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect()
    }

    #[test]
    fn a_cross_site_browser_request_is_refused_unless_cors_trusts_it() {
        let off = CorsConfig::default();
        let on = CorsConfig {
            enabled: true,
            allow_origins: vec!["https://good.test".into()],
            ..CorsConfig::default()
        };
        let host = Some("127.0.0.1:8000");
        // Not from a browser page: no Origin, no Sec-Fetch-Site.
        assert!(cross_origin_allowed(&hdrs(&[]), host, &off));
        // A hostile page posting to a local app.
        let evil = hdrs(&[("origin", "https://evil.test")]);
        assert!(!cross_origin_allowed(&evil, host, &off));
        assert!(!cross_origin_allowed(&evil, host, &on));
        assert!(!cross_origin_allowed(&hdrs(&[("origin", "null")]), host, &off));
        let fetch_meta = hdrs(&[("origin", "https://evil.test"), ("sec-fetch-site", "cross-site")]);
        assert!(!cross_origin_allowed(&fetch_meta, host, &off));
        let same_site = hdrs(&[("origin", "https://a.good.test"), ("sec-fetch-site", "same-site")]);
        assert!(!cross_origin_allowed(&same_site, host, &on));
        assert!(!cross_origin_allowed(&hdrs(&[("sec-fetch-site", "cross-site")]), host, &off));
        // Same origin, by Origin == Host or by Sec-Fetch-Site.
        assert!(cross_origin_allowed(&hdrs(&[("origin", "http://127.0.0.1:8000")]), host, &off));
        assert!(!cross_origin_allowed(&hdrs(&[("origin", "http://127.0.0.1:9999")]), host, &off));
        let proxied = hdrs(&[("origin", "https://app.test"), ("sec-fetch-site", "same-origin")]);
        assert!(cross_origin_allowed(&proxied, host, &off), "Host rewritten by a proxy");
        // An origin CORS already trusts.
        let good = hdrs(&[("origin", "https://good.test"), ("sec-fetch-site", "cross-site")]);
        assert!(cross_origin_allowed(&good, host, &on));
        assert!(!cross_origin_allowed(&good, host, &off), "trusted only while CORS is on");
    }

    #[test]
    fn hsts_only_on_https() {
        let cfg = SecurityHeaders::default();
        let plain = security_headers(&cfg, false);
        let tls = security_headers(&cfg, true);
        assert!(!plain.iter().any(|(k, _)| k == "strict-transport-security"));
        assert!(tls.iter().any(|(k, _)| k == "strict-transport-security"));
    }

    #[test]
    fn nosniff_is_always_present_when_enabled() {
        let h = security_headers(&SecurityHeaders::default(), false);
        assert!(h.contains(&("x-content-type-options".into(), "nosniff".into())));
    }

    fn host(value: &str) -> BTreeMap<String, String> {
        BTreeMap::from([("host".to_string(), value.to_string())])
    }

    #[test]
    fn listen_hosts_bracketed_or_not() {
        // Review round 1: "[::1]" was not loopback, so the Host check was off.
        for h in ["[::1]", "::1", "127.0.0.1", "127.0.0.2", "localhost", "LOCALHOST"] {
            assert!(is_loopback_host(h), "{h}");
        }
        for h in ["0.0.0.0", "::", "[::]", "10.0.0.1", "example.com", "", "[::1"] {
            assert!(!is_loopback_host(h), "{h}");
        }
        assert_eq!(listen_ip("[::1]"), Some("::1".parse().unwrap()));
        assert_eq!(listen_ip("localhost"), Some("127.0.0.1".parse().unwrap()));
        assert_eq!(listen_ip("example.com"), None);
    }

    #[test]
    fn host_names_this_machine_or_an_allowed_name() {
        let none: Vec<String> = vec![];
        for ok in ["localhost", "localhost:8765", "LOCALHOST:1", "127.0.0.1", "127.0.0.1:80", "127.0.0.2:9", "[::1]",
                   "[::1]:8765", "[0:0:0:0:0:0:0:1]:1"] {
            assert!(host_allowed(&host(ok), &none), "{ok} should pass");
        }
        for bad in ["evil.example", "evil.example:8765", "localhost.evil.example", "localhost.evil.example:1",
                    "localhost.", "localhost.:8765", "user@localhost", "localhost:80@evil", "127.0.0.1.nip.io",
                    "0x7f.1", "2130706433", "127.1", "::1", "[::1", "[::1]x", "localhost:", "localhost:8a", "",
                    " ", "localhost, evil.example", "evil.example, localhost", "10.0.0.1", "0.0.0.0", "[::]",
                    "[::ffff:127.0.0.1]"] {
            assert!(!host_allowed(&host(bad), &none), "{bad:?} should be refused");
        }
        assert!(!host_allowed(&BTreeMap::new(), &none), "a missing Host is refused");
        let allowed = vec!["tools.internal".to_string(), "[fd00::1]".to_string()];
        assert!(host_allowed(&host("Tools.Internal:8080"), &allowed));
        assert!(host_allowed(&host("[fd00::1]:1"), &allowed));
        assert!(!host_allowed(&host("tools.internal.evil"), &allowed));
        assert!(!host_allowed(&host("evil.tools.internal"), &allowed));
    }
}
