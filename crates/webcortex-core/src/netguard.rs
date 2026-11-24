//! Address classes for outbound connections (2.11, tool servers).
//!
//! The same classes as the shared Python guard core's `classify_ip`: an address is public,
//! loopback, private, link-local, CGNAT, multicast, reserved or a cloud metadata address;
//! IPv4-mapped, NAT64 and 6to4 forms are judged by the IPv4 address they carry. A tool
//! server's proxy upstreams resolve through [`VettedResolver`], which refuses a name that
//! resolves to anything but public addresses (loopback, private, link-local and CGNAT when the
//! upstream says `allow_private`; metadata, multicast and reserved never). Every answer is
//! checked, so a rebinding name that answers public and then private is refused.

use std::net::{IpAddr, Ipv4Addr, SocketAddr};

/// The cloud metadata addresses (AWS, GCP, Azure, Alibaba, Oracle and the IPv6 forms).
const METADATA: [&str; 12] = ["169.254.169.254", "169.254.170.2", "169.254.170.23", "169.254.169.253", "169.254.0.23", "169.254.42.42", "fd20:ce::254",
                             "100.100.100.200", "168.63.129.16", "192.0.0.192", "fd00:ec2::254", "fd00:ec2::23"];

/// Classes `allow_private` admits. Metadata, multicast and reserved never are.
pub const PRIVATE_CLASSES: [&str; 4] = ["loopback", "private", "link_local", "cgnat"];

fn v4_class(ip: Ipv4Addr) -> &'static str {
    let o = ip.octets();
    let in_net = |base: [u8; 4], bits: u32| {
        let mask = if bits == 0 { 0 } else { u32::MAX << (32 - bits) };
        (u32::from(ip) & mask) == (u32::from(Ipv4Addr::from(base)) & mask)
    };
    if ip.is_loopback() {
        "loopback"
    } else if ip.is_multicast() {
        "multicast"
    } else if ip.is_link_local() {
        "link_local"
    } else if in_net([0, 0, 0, 0], 8) || in_net([192, 0, 0, 0], 24) || in_net([192, 0, 2, 0], 24)
        || in_net([198, 18, 0, 0], 15) || in_net([198, 51, 100, 0], 24) || in_net([203, 0, 113, 0], 24)
        || in_net([240, 0, 0, 0], 4) || ip.is_broadcast()
    {
        "reserved"
    } else if ip.is_private() {
        "private"
    } else if o[0] == 100 && (64..128).contains(&o[1]) {
        "cgnat"
    } else {
        "public"
    }
}

/// The class of an address, as the shared guard core's `classify_ip`.
pub fn ip_class(ip: IpAddr) -> &'static str {
    if METADATA.iter().any(|m| m.parse::<IpAddr>().is_ok_and(|x| x == ip)) {
        return "metadata";
    }
    match ip {
        IpAddr::V4(v4) => v4_class(v4),
        IpAddr::V6(v6) => {
            if let Some(mapped) = v6.to_ipv4_mapped() {
                return ip_class(IpAddr::V4(mapped));
            }
            let s = v6.segments();
            let carried = |hi: u16, lo: u16| Ipv4Addr::from((u32::from(hi) << 16) | u32::from(lo));
            if s[..6] == [0x64, 0xff9b, 0, 0, 0, 0] || (s[0] == 0x64 && s[1] == 0xff9b && s[2] == 1) {
                return ip_class(IpAddr::V4(carried(s[6], s[7])));
            }
            if s[0] == 0x2002 {
                return ip_class(IpAddr::V4(carried(s[1], s[2])));
            }
            if v6.is_loopback() {
                "loopback"
            } else if (s[0] & 0xff00) == 0 {
                // ::/8 (IETF reserved): the IPv4-compatible ::a.b.c.d and the IPv4-translated
                // ::ffff:0:a.b.c.d forms included, as Python's ipaddress has them (review round 1:
                // Rust called ::7f00:1 public).
                "reserved"
            } else if v6.is_multicast() {
                "multicast"
            } else if (s[0] & 0xffc0) == 0xfe80 {
                "link_local"
            } else if v6.is_unspecified() || s[0] == 0x2001 && (s[1] == 0x0db8 || s[1] < 0x0200)
                || (s[0] == 0x0100 && s[1..4] == [0, 0, 0]) || (s[0] & 0xfff0) == 0x3ff0 || s[0] == 0x5f00
            {
                "reserved"
            } else if (s[0] & 0xfe00) == 0xfc00 || (s[0] & 0xffc0) == 0xfec0 {
                "private"
            } else {
                "public"
            }
        }
    }
}

/// Whether a connection to `ip` is allowed for an upstream with `allow_private`.
pub fn allowed(ip: IpAddr, allow_private: bool) -> bool {
    let class = ip_class(ip);
    class == "public" || (allow_private && PRIVATE_CLASSES.contains(&class))
}

/// A DNS resolver for the proxy client that refuses a name resolving to an address the
/// upstream may not reach (error text carries WC702, so the call answers with that code).
#[derive(Debug, Clone, Copy)]
pub struct VettedResolver {
    pub allow_private: bool,
}

impl reqwest::dns::Resolve for VettedResolver {
    fn resolve(&self, name: reqwest::dns::Name) -> reqwest::dns::Resolving {
        let allow_private = self.allow_private;
        Box::pin(async move {
            let host = name.as_str().to_string();
            let addrs: Vec<SocketAddr> = tokio::net::lookup_host((host.as_str(), 0)).await?.collect();
            if addrs.is_empty() {
                return Err(format!("{host} has no addresses").into());
            }
            if let Some(bad) = addrs.iter().find(|a| !allowed(a.ip(), allow_private)) {
                let class = ip_class(bad.ip()).replace('_', "-");
                return Err(format!("WC702: {host} resolves to a {class} address, which this upstream may not reach")
                    .into());
            }
            Ok(Box::new(addrs.into_iter()) as reqwest::dns::Addrs)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ipv4_compatible_and_translated_forms_are_reserved() {
        // Review round 1: these were public in Rust and reserved in Python.
        for a in ["::7f00:1", "::a00:1", "::808:808", "::ffff:0:7f00:1", "::ffff:0:a00:1", "::ffff:0:808:808"] {
            assert_eq!(ip_class(a.parse().unwrap()), "reserved", "{a}");
        }
        assert_eq!(ip_class("::1".parse().unwrap()), "loopback");
        assert_eq!(ip_class("::ffff:127.0.0.1".parse().unwrap()), "loopback");
        assert_eq!(ip_class("169.254.170.23".parse().unwrap()), "metadata");
        assert!(!allowed("::7f00:1".parse().unwrap(), true));
    }

    #[test]
    fn the_classes_of_the_shared_vectors() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../tests/agent_security_vectors.json");
        let v: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        let cases = v["classify_ip"].as_array().expect("classify_ip vectors");
        assert!(cases.len() > 20);
        for case in cases {
            let (addr, want) = (case[0].as_str().expect("address"), case[1].as_str().expect("class"));
            let ip = addr.trim_matches(['[', ']']).parse::<IpAddr>().expect("an address");
            assert_eq!(ip_class(ip), want, "{addr}");
        }
    }

    #[test]
    fn allow_private_never_admits_metadata() {
        assert!(allowed("8.8.8.8".parse().unwrap(), false));
        assert!(!allowed("127.0.0.1".parse().unwrap(), false));
        assert!(allowed("127.0.0.1".parse().unwrap(), true));
        assert!(!allowed("169.254.169.254".parse().unwrap(), true));
        assert!(!allowed("::ffff:10.0.0.1".parse().unwrap(), false));
        assert!(!allowed("64:ff9b::a9fe:a9fe".parse().unwrap(), true), "NAT64 metadata");
        assert!(!allowed(std::net::Ipv6Addr::UNSPECIFIED.into(), true));
    }
}
