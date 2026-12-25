//! Applies file changes to a directory tree, touching only the directories on
//! the changed paths. The counterpart of `update_tree` in `tri/trees.py`.

use std::collections::btree_map::{BTreeMap, Entry as Slot};

use crate::codec::{self, Entry, Node};
use crate::error::{Error, Result};

/// Files to set by path, or `None` to delete one.
pub type Changes = BTreeMap<String, Option<Entry>>;

pub(crate) struct Encoded {
    pub id: String,
    pub digest: String,
    pub stored: String,
}

/// Apply `changes` under `root` and return the new nodes. The root is last.
pub(crate) fn update(root: Node, changes: Changes, mut load: impl FnMut(&str) -> Result<Node>) -> Result<Vec<Encoded>> {
    // Every directory on a changed path, by path. A parent's path is a prefix
    // of its children's, so it sorts before them.
    let mut open = BTreeMap::from([(String::new(), root)]);
    for (path, entry) in changes {
        let mut parent = "";
        for (end, _) in path.match_indices('/') {
            let directory = &path[..end];
            let child = open[parent].dirs.get(file_name(directory)).cloned();
            if let Slot::Vacant(slot) = open.entry(directory.into()) {
                slot.insert(child.map_or_else(|| Ok(Node::default()), |id| load(&id))?);
            }
            parent = directory;
        }
        let files = &mut open.get_mut(parent).expect("opened above").files;
        match entry {
            Some(mut entry) => {
                // The blob row supplies the digest.
                entry.remove("hash");
                files.insert(file_name(&path).into(), entry);
            }
            None => {
                files.remove(file_name(&path));
            }
        }
    }

    let mut nodes = Vec::with_capacity(open.len());
    while let Some((path, node)) = open.pop_last() {
        if let Some(name) = node.dirs.keys().find(|name| node.files.contains_key(*name)) {
            return Err(Error::InvalidPath(format!(
                "{name:?} in {path:?} would be both a file and a directory"
            )));
        }
        let parent = path.rsplit_once('/').map_or("", |(parent, _)| parent);
        // The root has no parent left to update, and is stored even when empty.
        let parent = open.get_mut(parent);
        match parent {
            Some(parent) if node.dirs.is_empty() && node.files.is_empty() => {
                parent.dirs.remove(file_name(&path));
            }
            parent => {
                let (digest, stored) = codec::encode_node(&node);
                let id = format!("tree_{}", &digest[..16]);
                if let Some(parent) = parent {
                    parent.dirs.insert(file_name(&path).into(), id.clone());
                }
                nodes.push(Encoded { id, digest, stored });
            }
        }
    }
    Ok(nodes)
}

fn file_name(path: &str) -> &str {
    path.rsplit_once('/').map_or(path, |(_, name)| name)
}

/// Accept only the normalized relative paths that `normalize_path` in
/// `tri/cli.py` returns.
pub(crate) fn check_path(path: &str) -> Result<()> {
    if path.contains('\\') || path.split('/').any(|part| matches!(part, "" | "." | "..")) {
        return Err(Error::InvalidPath(format!(
            "{path:?} is not a normalized relative path"
        )));
    }
    Ok(())
}
