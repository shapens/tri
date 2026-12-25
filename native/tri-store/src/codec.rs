//! Stored forms of blobs and tree nodes, matching `tri/cli.py` and `tri/trees.py`.

use std::collections::BTreeMap;
use std::io::{self, Read, Write as _};

use base64::prelude::{Engine, BASE64_STANDARD};
use flate2::read::ZlibDecoder;
use flate2::write::ZlibEncoder;
use flate2::Compression;
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

use crate::error::{Error, Result};

const BLOB_MAGIC: &[u8] = b"TRIZ1\0";
const NODE_PREFIX: &str = "TRIH1:";
const NODE_ZLIB_PREFIX: &str = "TRIH1Z:";
const FLAT_ZLIB_PREFIX: &str = "TRIJ1:";

/// A file entry as stored in a tree: `blob`, `size`, `mode`, `symlink_target`.
pub type Entry = Map<String, Value>;

#[derive(Debug, Default, PartialEq)]
pub struct Node {
    pub dirs: BTreeMap<String, String>,
    pub files: BTreeMap<String, Entry>,
}

#[derive(Debug, PartialEq)]
pub enum Tree {
    Node(Node),
    /// Written before trees were split by directory: every path in one row.
    Flat(BTreeMap<String, Entry>),
}

pub fn sha256_hex(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

pub(crate) fn inflate(data: &[u8]) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    ZlibDecoder::new(data)
        .read_to_end(&mut out)
        .map_err(|error| Error::Corrupt(format!("zlib: {error}")))?;
    Ok(out)
}

fn deflate(data: &[u8]) -> Vec<u8> {
    let mut out = ZlibEncoder::new(Vec::new(), Compression::default());
    out.write_all(data)
        .and_then(|()| out.finish())
        .expect("compressing to memory")
}

/// The form a blob file is stored in: compressed when that is smaller.
pub fn pack_blob(data: &[u8]) -> Vec<u8> {
    let packed = [BLOB_MAGIC, &deflate(data)].concat();
    if packed.len() < data.len() {
        packed
    } else {
        data.to_vec()
    }
}

/// Return the content of a stored blob, checked against its digest.
///
/// Older writers could store raw bytes that happen to start with the
/// compression marker, so the digest decides which form this is.
pub fn unpack_blob(stored: Vec<u8>, digest: &str) -> Result<Vec<u8>> {
    if sha256_hex(&stored) == digest {
        return Ok(stored);
    }
    if let Some(compressed) = stored.strip_prefix(BLOB_MAGIC) {
        let data = inflate(compressed)?;
        if sha256_hex(&data) == digest {
            return Ok(data);
        }
    }
    Err(Error::Corrupt(format!("blob {digest} does not match its digest")))
}

pub(crate) fn decode_base64(text: &str) -> Result<Vec<u8>> {
    BASE64_STANDARD
        .decode(text)
        .map_err(|error| Error::Corrupt(format!("base64: {error}")))
}

pub fn decode_tree(stored: &str) -> Result<Tree> {
    if let Some(raw) = stored.strip_prefix(NODE_PREFIX) {
        node(raw.as_bytes()).map(Tree::Node)
    } else if let Some(text) = stored.strip_prefix(NODE_ZLIB_PREFIX) {
        node(&inflate(&decode_base64(text)?)?).map(Tree::Node)
    } else if let Some(text) = stored.strip_prefix(FLAT_ZLIB_PREFIX) {
        entries(json(&inflate(&decode_base64(text)?)?)?).map(Tree::Flat)
    } else if stored.is_empty() {
        Ok(Tree::Flat(BTreeMap::new()))
    } else {
        entries(json(stored.as_bytes())?).map(Tree::Flat)
    }
}

fn json(raw: &[u8]) -> Result<Value> {
    serde_json::from_slice(raw).map_err(|error| Error::Corrupt(format!("tree JSON: {error}")))
}

fn node(raw: &[u8]) -> Result<Node> {
    let Value::Object(mut fields) = json(raw)? else {
        return Err(Error::Corrupt("tree node is not an object".into()));
    };
    let mut dirs = BTreeMap::new();
    if let Some(Value::Object(children)) = fields.remove("d") {
        for (name, id) in children {
            let Value::String(id) = id else {
                return Err(Error::Corrupt(format!("directory {name:?} has no tree id")));
            };
            dirs.insert(name, id);
        }
    }
    let files = entries(fields.remove("f").unwrap_or_else(|| Value::Object(Map::new())))?;
    Ok(Node { dirs, files })
}

fn entries(value: Value) -> Result<BTreeMap<String, Entry>> {
    let Value::Object(fields) = value else {
        return Err(Error::Corrupt("tree entries are not an object".into()));
    };
    fields
        .into_iter()
        .map(|(name, entry)| match entry {
            Value::Object(entry) => Ok((name, entry)),
            _ => Err(Error::Corrupt(format!("entry {name:?} is not an object"))),
        })
        .collect()
}

fn node_json(node: &Node) -> String {
    let dirs = node.dirs.iter().map(|(name, id)| (name.clone(), id.clone().into()));
    let files = node
        .files
        .iter()
        .map(|(name, entry)| (name.clone(), entry.clone().into()));
    let mut payload = Map::new();
    payload.insert("d".into(), Value::Object(dirs.collect()));
    payload.insert("f".into(), Value::Object(files.collect()));
    canonical_json(&Value::Object(payload))
}

/// The digest that names a node: SHA-256 of its canonical JSON.
pub fn node_digest(node: &Node) -> String {
    sha256_hex(node_json(node).as_bytes())
}

/// A node's digest and the text stored for it.
pub fn encode_node(node: &Node) -> (String, String) {
    let raw = node_json(node);
    let digest = sha256_hex(raw.as_bytes());
    let packed = format!("{NODE_ZLIB_PREFIX}{}", BASE64_STANDARD.encode(deflate(raw.as_bytes())));
    if packed.len() < raw.len() + NODE_PREFIX.len() {
        (digest, packed)
    } else {
        (digest, format!("{NODE_PREFIX}{raw}"))
    }
}

/// Python's `json.dumps(value, sort_keys=True, separators=(",", ":"))`.
///
/// `serde_json::Map` is sorted by default, and UTF-8 byte order is code point
/// order, so only Python's escaping of DEL and non-ASCII characters is added here.
pub fn canonical_json(value: &Value) -> String {
    struct Ascii;
    impl serde_json::ser::Formatter for Ascii {
        fn write_string_fragment<W: ?Sized + io::Write>(&mut self, out: &mut W, text: &str) -> io::Result<()> {
            for ch in text.chars() {
                // Python escapes DEL too; serde_json passes it through.
                if ch.is_ascii() && ch != '\x7f' {
                    out.write_all(&[ch as u8])?;
                } else {
                    for unit in ch.encode_utf16(&mut [0; 2]) {
                        write!(out, "\\u{unit:04x}")?;
                    }
                }
            }
            Ok(())
        }
    }
    let mut out = Vec::new();
    let mut serializer = serde_json::Serializer::with_formatter(&mut out, Ascii);
    serde::Serialize::serialize(value, &mut serializer).expect("a JSON value serializes to memory");
    String::from_utf8(out).expect("the formatter writes ASCII")
}
