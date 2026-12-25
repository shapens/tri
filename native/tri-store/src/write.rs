//! Writes blobs, trees, and snapshots in the form `tri/cli.py` stores them.

use std::collections::BTreeMap;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::Write as _;
use std::ops::Deref;
use std::path::Path;

use rusqlite::{params, Connection, OpenFlags, OptionalExtension, TransactionBehavior};
use serde_json::{json, Value};

use crate::codec::{self, Entry, Node, Tree};
use crate::error::{Error, Result};
use crate::store::{self, Store};
use crate::tree::{self, Changes};

/// A store opened for writing.
pub struct Writer {
    store: Store,
}

/// One write transaction. Dropping it without [`Transaction::commit`] undoes it.
///
/// It holds SQLite's write lock from the start, so garbage collection cannot
/// purge content between the check that it exists and the commit that uses it.
pub struct Transaction<'a> {
    store: &'a Store,
    tx: rusqlite::Transaction<'a>,
    now: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Blob {
    pub id: String,
    pub digest: String,
    pub size: usize,
}

#[derive(Debug, Clone, PartialEq)]
pub struct TreeId {
    pub id: String,
    pub digest: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Snapshot {
    pub id: String,
    pub root_tree: String,
    pub content_fingerprint: String,
}

impl Blob {
    /// The tree entry for a file with this content.
    pub fn entry(&self, mode: &str) -> Entry {
        Entry::from_iter([
            ("blob".into(), self.id.as_str().into()),
            ("mode".into(), mode.into()),
            ("size".into(), self.size.into()),
        ])
    }
}

impl Writer {
    pub fn open(home: &Path) -> Result<Writer> {
        // Other nodes would see rows whose content never reached them.
        for name in ["TRI_DATABASE_URL", "TRI_OBJECT_STORE"] {
            if env::var_os(name).is_some_and(|value| !value.is_empty()) {
                return Err(Error::Unsupported(format!(
                    "{name} is set, and only local SQLite stores can be written"
                )));
            }
        }
        let lock = store::open_lock(home)?;
        let path = home.join("tri.sqlite3");
        if !path.exists() {
            unpack(home, &path)?;
        }
        let conn = Connection::open_with_flags(
            &path,
            OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )?;
        Ok(Writer {
            store: Store::new(home, conn, lock)?,
        })
    }

    pub fn store(&self) -> &Store {
        &self.store
    }

    pub fn begin(&mut self) -> Result<Transaction<'_>> {
        // Sound because `&mut self` allows one transaction at a time.
        let tx = rusqlite::Transaction::new_unchecked(&self.store.conn, TransactionBehavior::Immediate)?;
        let now = tx.query_row("SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')", [], |row| row.get(0))?;
        Ok(Transaction {
            store: &self.store,
            tx,
            now,
        })
    }
}

/// Replace a packed database with the SQLite file, under the lock that Python
/// holds to pack, unpack, and set up a store.
fn unpack(home: &Path, path: &Path) -> Result<()> {
    // Windows refuses to lock a file opened only for appending.
    let admin = OpenOptions::new()
        .read(true)
        .create(true)
        .append(true)
        .open(home.join("tri.sqlite3.admin.lock"))?;
    admin.lock()?;
    if path.exists() {
        return Ok(());
    }
    let raw = store::unpack_db(home)?;
    let tmp = home.join("tri.sqlite3.unpacking");
    let mut file = File::create(&tmp)?;
    file.write_all(&raw)?;
    file.sync_all()?;
    drop(file);
    fs::rename(&tmp, path)?;
    Ok(())
}

/// Reads inside a transaction see its own writes.
impl Deref for Transaction<'_> {
    type Target = Store;

    fn deref(&self) -> &Store {
        self.store
    }
}

impl Transaction<'_> {
    pub fn commit(self) -> Result<()> {
        Ok(self.tx.commit()?)
    }

    /// Store content, or keep what is already stored for it.
    pub fn put_blob(&self, data: &[u8]) -> Result<Blob> {
        let digest = codec::sha256_hex(data);
        let id = format!("blob_{}", &digest[..16]);
        let blob = Blob {
            id: id.clone(),
            digest: digest.clone(),
            size: data.len(),
        };
        let row: Option<(String, String, bool, bool)> = self
            .tx
            .prepare_cached(
                "SELECT hash, object_path, purged_at IS NOT NULL, inline_data IS NOT NULL FROM blobs WHERE id = ?1",
            )?
            .query_row([&id], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)))
            .optional()?;
        match row {
            None => {
                self.tx
                    .prepare_cached(
                        "INSERT INTO blobs (id, hash, size, object_path, created_at, last_referenced_at)
                         VALUES (?1, ?2, ?3, '', ?4, ?4)",
                    )?
                    .execute(params![id, digest, data.len() as i64, self.now])?;
            }
            Some((stored, ..)) if stored != digest => return Err(collision(&id)),
            Some((_, path, purged, inline)) => {
                if !purged && (inline || self.store.blob_file(&path, &digest).exists()) {
                    self.tx
                        .prepare_cached("UPDATE blobs SET last_referenced_at = ?2 WHERE id = ?1")?
                        .execute([&id, &self.now])?;
                    return Ok(blob);
                }
                self.tx
                    .prepare_cached(
                        "UPDATE blobs SET last_referenced_at = ?2, purged_at = NULL, inline_data = NULL, object_path = ''
                         WHERE id = ?1",
                    )?
                    .execute([&id, &self.now])?;
            }
        }
        let file = self.store.blob_file("", &digest);
        // A write that was rolled back leaves its file, which is still good.
        if !file.exists() {
            fs::create_dir_all(file.parent().expect("inside the blob directory"))?;
            // The write lock makes this the only writer of this name.
            let tmp = file.with_file_name(format!(".{digest}.tmp"));
            fs::write(&tmp, codec::pack_blob(data))?;
            fs::rename(&tmp, &file)?;
        }
        Ok(blob)
    }

    /// Store a tree of only these files.
    pub fn put_tree(&self, files: BTreeMap<String, Entry>) -> Result<TreeId> {
        files.keys().try_for_each(|path| tree::check_path(path))?;
        self.write_files(files)
    }

    fn write_files(&self, files: BTreeMap<String, Entry>) -> Result<TreeId> {
        let changes = files.into_iter().map(|(path, entry)| (path, Some(entry))).collect();
        self.write_tree(Node::default(), changes)
    }

    /// Store the tree `base` with `changes` applied.
    ///
    /// Work follows the changed paths, not the size of the tree. Directories that
    /// did not change are not touched, so `base` must be a tree that garbage
    /// collection keeps until this commits, such as a workspace head.
    pub fn update_tree(&self, base: &str, changes: Changes) -> Result<TreeId> {
        changes.keys().try_for_each(|path| tree::check_path(path))?;
        match self.store.tree(base)? {
            Tree::Node(root) => self.write_tree(root, changes),
            Tree::Flat(mut files) => {
                for (path, entry) in changes {
                    match entry {
                        Some(entry) => files.insert(path, entry),
                        None => files.remove(&path),
                    };
                }
                self.write_files(files)
            }
        }
    }

    fn write_tree(&self, root: Node, changes: Changes) -> Result<TreeId> {
        let nodes = tree::update(root, changes, |id| self.store.node(id))?;
        for node in &nodes {
            // Storing a node again protects it from garbage collection, and
            // restores it if it was purged.
            let written = self
                .tx
                .prepare_cached(
                    "INSERT INTO trees (id, hash, entries_json, created_at, last_referenced_at)
                     VALUES (?1, ?2, ?3, ?4, ?4)
                     ON CONFLICT (id) DO UPDATE SET
                       last_referenced_at = excluded.last_referenced_at,
                       entries_json = CASE WHEN purged_at IS NULL THEN entries_json ELSE excluded.entries_json END,
                       purged_at = NULL
                     WHERE hash = excluded.hash",
                )?
                .execute([&node.id, &node.digest, &node.stored, &self.now])?;
            if written == 0 {
                return Err(collision(&node.id));
            }
        }
        let root = nodes.into_iter().next_back().expect("the root is always stored");
        Ok(TreeId {
            id: root.id,
            digest: root.digest,
        })
    }

    pub fn create_snapshot(
        &self,
        project: &str,
        tree: &TreeId,
        parents: &[&str],
        source: &str,
        actor: &str,
        metadata: &Value,
    ) -> Result<Snapshot> {
        let identity = json!({"tree": tree.digest, "parents": parents, "source": source});
        let digest = codec::sha256_hex(codec::canonical_json(&identity).as_bytes());
        let content_fingerprint = format!("sha256:{digest}");
        let id = self
            .tx
            .prepare_cached(
                "INSERT INTO snapshots (
                   id, project_id, root_tree_id, parent_ids_json, source,
                   content_fingerprint, created_by, created_at, metadata_json
                 ) VALUES ('snap_' || lower(hex(randomblob(6))), ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
                 RETURNING id",
            )?
            .query_row(
                params![
                    project,
                    tree.id,
                    codec::canonical_json(&json!(parents)),
                    source,
                    content_fingerprint,
                    actor,
                    self.now,
                    codec::canonical_json(metadata),
                ],
                |row| row.get(0),
            )?;
        Ok(Snapshot {
            id,
            root_tree: tree.id.clone(),
            content_fingerprint,
        })
    }
}

/// Ids keep 64 bits of the digest, so two contents can in principle share one.
fn collision(id: &str) -> Error {
    Error::Corrupt(format!("{id} already holds different content"))
}
