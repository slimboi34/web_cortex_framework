//! Cursor pagination for the list methods.
//!
//! A cursor is base64url of `{"o": offset, "h": hash}`, where `h` hashes the
//! names this caller can see. A cursor from another caller, or from before the
//! list changed, no longer matches and is refused (`-32602`), as is one that
//! does not decode.

use serde_json::{Value, json};

/// FNV-1a over the names, so a cursor stays valid across processes of the
/// same app (a stdio client that restarts its server mid-listing).
fn fingerprint(names: &[String]) -> u64 {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for n in names {
        for b in n.bytes().chain(std::iter::once(0)) {
            h ^= u64::from(b);
            h = h.wrapping_mul(0x0100_0000_01b3);
        }
    }
    h
}

fn encode(offset: usize, hash: u64) -> String {
    use base64::Engine as _;
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(json!({"o": offset, "h": hash.to_string()}).to_string())
}

fn decode(cursor: &str) -> Option<(usize, u64)> {
    use base64::Engine as _;
    let bytes = base64::engine::general_purpose::URL_SAFE_NO_PAD.decode(cursor.trim_end_matches('=')).ok()?;
    let v: Value = serde_json::from_slice(&bytes).ok()?;
    let offset = usize::try_from(v.get("o")?.as_u64()?).ok()?;
    let hash = v.get("h")?.as_str()?.parse().ok()?;
    Some((offset, hash))
}

/// One page of `items` (each named by `names`, in the same order) from
/// `params.cursor`. `Err` is the `-32602` message for a bad cursor.
pub fn page(items: Vec<Value>, names: &[String], params: &Value, page_size: usize) -> Result<(Vec<Value>, Option<String>), String> {
    let hash = fingerprint(names);
    let start = match params.get("cursor") {
        None | Some(Value::Null) => 0,
        Some(Value::String(c)) => match decode(c) {
            Some((offset, h)) if h == hash && offset <= items.len() => offset,
            Some(_) => return Err("the cursor is stale: the list changed or it came from another caller; list again from the start".into()),
            None => return Err("the cursor is not one this server issued".into()),
        },
        Some(_) => return Err("'cursor' must be a string".into()),
    };
    let size = page_size.max(1);
    let end = start.saturating_add(size).min(items.len());
    let next = (end < items.len()).then(|| encode(end, hash));
    Ok((items.into_iter().skip(start).take(end - start).collect(), next))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pages_walk_the_list_and_refuse_stale_or_forged_cursors() {
        let names: Vec<String> = (0..450).map(|i| format!("t{i}")).collect();
        let items: Vec<Value> = names.iter().map(|n| json!({"name": n})).collect();
        let mut seen = Vec::new();
        let mut cursor = Value::Null;
        let mut pages = 0;
        loop {
            let (got, next) = page(items.clone(), &names, &json!({"cursor": cursor}), 200).unwrap();
            pages += 1;
            seen.extend(got);
            match next {
                Some(c) => cursor = json!(c),
                None => break,
            }
        }
        assert_eq!((pages, seen.len()), (3, 450));
        assert_eq!(seen, items);
        // The same cursor against a different list is stale.
        let (_, next) = page(items.clone(), &names, &json!({}), 200).unwrap();
        let fewer: Vec<String> = names[..300].to_vec();
        let stale = page(items[..300].to_vec(), &fewer, &json!({"cursor": next.clone().unwrap()}), 200);
        assert!(stale.unwrap_err().contains("stale"));
        assert!(page(items.clone(), &names, &json!({"cursor": "nope!"}), 200).is_err());
        assert!(page(items.clone(), &names, &json!({"cursor": 3}), 200).is_err());
        let past_end = encode(9999, fingerprint(&names));
        assert!(page(items, &names, &json!({"cursor": past_end}), 200).is_err());
    }
}
