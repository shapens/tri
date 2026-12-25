//! A read-only view of a SQLite store written by `tri/cli.py`.

use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File};
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::time::Duration;

use rusqlite::{Connection, OpenFlags, OptionalExtension};

use crate::codec::{self, Entry, Node, Tree};
use crate::error::{Error, Result};

const PACKED_MAGIC: &[u8] = b"TRIDB1\0";

pub struct Store {
    conn: Connection,
    blobs: PathBuf,
    /// Python packs and unlinks the database only while holding this lock
    /// exclusively, so holding it shared keeps the open file in place.
    _open_lock: File,
}

#[derive(Debug, Default, PartialEq)]
pub struct Verified {
    pub snapshots: usize,
    pub trees: usize,
    pub blobs: usize,
    pub purged: usize,
}

impl Store {
    pub fn open(home: &Path) -> Result<Store> {
        let lock = File::open(home.join("tri.sqlite3.lock")).map_err(|error| match error.kind() {
            ErrorKind::NotFound => Error::NotFound(format!("no Tri store in {}", home.display())),
            _ => Error::Io(error),
        })?;
        lock.lock_shared()?;
        let path = home.join("tri.sqlite3");
        let conn = if path.exists() {
            Connection::open_with_flags(
                &path,
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            )?
        } else {
            // A small store is compressed when its last user closes it.
            let packed = fs::read(home.join("tri.sqlite3.tri"))?;
            let raw = codec::inflate(packed.strip_prefix(PACKED_MAGIC).unwrap_or(&packed))?;
            let mut conn = Connection::open_in_memory()?;
            conn.deserialize_read_exact("main", raw.as_slice(), raw.len(), true)?;
            conn
        };
        conn.busy_timeout(Duration::from_secs(30))?;
        Ok(Store {
            conn,
            blobs: home.join("objects").join("blobs"),
            _open_lock: lock,
        })
    }

    pub fn snapshot_tree(&self, snapshot: &str) -> Result<String> {
        self.conn
            .prepare_cached("SELECT root_tree_id FROM snapshots WHERE id = ?1")?
            .query_row([snapshot], |row| row.get(0))
            .optional()?
            .ok_or_else(|| Error::NotFound(snapshot.into()))
    }

    pub fn tree(&self, id: &str) -> Result<Tree> {
        let (stored, purged): (String, bool) = self
            .conn
            .prepare_cached("SELECT entries_json, purged_at IS NOT NULL FROM trees WHERE id = ?1")?
            .query_row([id], |row| Ok((row.get(0)?, row.get(1)?)))
            .optional()?
            .ok_or_else(|| Error::NotFound(id.into()))?;
        if purged {
            return Err(Error::Purged(id.into()));
        }
        codec::decode_tree(&stored)
    }

    fn node(&self, id: &str) -> Result<Node> {
        match self.tree(id)? {
            Tree::Node(node) => Ok(node),
            Tree::Flat(_) => Err(Error::Corrupt(format!("{id} is a flat tree inside a directory tree"))),
        }
    }

    /// Find one file, decoding only the directories on its path.
    pub fn entry(&self, snapshot: &str, path: &str) -> Result<Entry> {
        let missing = || Error::NotFound(path.into());
        let mut node = match self.tree(&self.snapshot_tree(snapshot)?)? {
            Tree::Flat(mut entries) => return entries.remove(path).ok_or_else(missing),
            Tree::Node(node) => node,
        };
        let mut rest = path;
        while let Some((name, tail)) = rest.split_once('/') {
            node = self.node(node.dirs.get(name).ok_or_else(missing)?)?;
            rest = tail;
        }
        node.files.remove(rest).ok_or_else(missing)
    }

    /// Every file in a snapshot, by path.
    pub fn files(&self, snapshot: &str) -> Result<BTreeMap<String, Entry>> {
        let mut pending = match self.tree(&self.snapshot_tree(snapshot)?)? {
            Tree::Flat(entries) => return Ok(entries),
            Tree::Node(node) => vec![(String::new(), node)],
        };
        let mut files = BTreeMap::new();
        while let Some((prefix, node)) = pending.pop() {
            files.extend(
                node.files
                    .into_iter()
                    .map(|(name, entry)| (format!("{prefix}{name}"), entry)),
            );
            for (name, id) in &node.dirs {
                pending.push((format!("{prefix}{name}/"), self.node(id)?));
            }
        }
        Ok(files)
    }

    /// Content of a blob, checked against its digest.
    pub fn blob(&self, id: &str) -> Result<Vec<u8>> {
        let (digest, path, purged, inline): (String, String, bool, Option<String>) = self
            .conn
            .prepare_cached("SELECT hash, object_path, purged_at IS NOT NULL, inline_data FROM blobs WHERE id = ?1")?
            .query_row([id], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)))
            .optional()?
            .ok_or_else(|| Error::NotFound(id.into()))?;
        if purged {
            return Err(Error::Purged(id.into()));
        }
        let stored = match inline {
            Some(text) => codec::decode_base64(&text)?,
            None => {
                // `join` keeps an absolute path, which older stores recorded.
                let file = if path.is_empty() {
                    self.blobs.join(digest.get(..2).unwrap_or_default()).join(&digest)
                } else {
                    self.blobs.join(path)
                };
                fs::read(file).map_err(|error| match error.kind() {
                    ErrorKind::NotFound => Error::NotFound(format!("content of {id}")),
                    _ => Error::Io(error),
                })?
            }
        };
        codec::unpack_blob(stored, &digest)
    }

    pub fn read(&self, snapshot: &str, path: &str) -> Result<Vec<u8>> {
        let entry = self.entry(snapshot, path)?;
        match entry.get("blob").and_then(|blob| blob.as_str()) {
            Some(blob) => self.blob(blob),
            None => Err(Error::NotFound(format!("{path} has no content"))),
        }
    }

    /// Re-derive every digest reachable from a snapshot, visiting each once.
    pub fn verify(&self) -> Result<Verified> {
        let mut statement = self.conn.prepare("SELECT root_tree_id FROM snapshots")?;
        let mut pending = statement
            .query_map([], |row| row.get(0))?
            .collect::<rusqlite::Result<Vec<String>>>()?;
        let mut done = Verified {
            snapshots: pending.len(),
            ..Verified::default()
        };
        let mut seen = HashSet::new();
        while let Some(id) = pending.pop() {
            if !seen.insert(id.clone()) {
                continue;
            }
            let files = match self.tree(&id) {
                Err(Error::Purged(_)) => {
                    done.purged += 1;
                    continue;
                }
                Err(error) => return Err(error),
                Ok(Tree::Flat(entries)) => entries,
                Ok(Tree::Node(node)) => {
                    let digest = codec::node_digest(&node);
                    if id.strip_prefix("tree_") != digest.get(..16) {
                        return Err(Error::Corrupt(format!("{id} does not match its digest")));
                    }
                    pending.extend(node.dirs.into_values());
                    node.files
                }
            };
            done.trees += 1;
            for entry in files.values() {
                let Some(blob) = entry.get("blob").and_then(|blob| blob.as_str()) else {
                    continue;
                };
                if !seen.insert(blob.to_owned()) {
                    continue;
                }
                match self.blob(blob) {
                    Ok(_) => done.blobs += 1,
                    Err(Error::Purged(_)) => done.purged += 1,
                    Err(error) => return Err(error),
                }
            }
        }
        Ok(done)
    }
}
