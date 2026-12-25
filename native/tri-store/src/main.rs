use std::collections::BTreeMap;
use std::io::{self, Write};
use std::path::Path;
use std::process::ExitCode;

use base64::prelude::{Engine, BASE64_STANDARD};
use serde::Deserialize;
use serde_json::json;
use tri_store::{codec, Changes, Error, Result, Store, Writer};

const USAGE: &str = "usage: tri-store verify <home>
       tri-store files <home> <snapshot>
       tri-store read <home> <snapshot> <path>
       tri-store write <home> <snapshot> <actor> < changes.json

`write` stores a new snapshot with the changes applied, and moves no workspace
or target to it, so garbage collection removes it after its grace period unless
something else refers to it by then. Changes are {path: {\"text\" or \"base64\": ..., \"mode\": \"100644\"}},
with null to delete a path.

Uses a store directly, with no access policy. For the store's owner only.";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct File {
    text: Option<String>,
    base64: Option<String>,
    mode: Option<String>,
}

fn write(home: &str, base: &str, actor: &str, input: BTreeMap<String, Option<File>>) -> Result<Vec<u8>> {
    let mut writer = Writer::open(Path::new(home))?;
    let write = writer.begin()?;
    let mut changes = Changes::new();
    for (path, file) in input {
        let Some(file) = file else {
            changes.insert(path, None);
            continue;
        };
        let mode = file.mode.as_deref().unwrap_or("100644");
        if !matches!(mode, "100644" | "100755" | "120000") {
            return Err(Error::Unsupported(format!("file mode {mode:?} for {path:?}")));
        }
        let data = match (file.text, file.base64) {
            (Some(text), None) => text.into_bytes(),
            (None, Some(text)) => BASE64_STANDARD
                .decode(text)
                .map_err(|error| Error::Unsupported(format!("base64 for {path:?}: {error}")))?,
            _ => return Err(Error::Unsupported(format!("{path:?} needs either text or base64"))),
        };
        let entry = write.put_blob(&data)?.entry(mode);
        changes.insert(path, Some(entry));
    }
    let project = write.snapshot_project(base)?;
    let tree = write.update_tree(&write.snapshot_tree(base)?, changes)?;
    let snapshot = write.create_snapshot(&project, &tree, &[base], "tri-store", actor, &json!({}))?;
    write.commit()?;
    let report = json!({
        "snapshot": snapshot.id,
        "root_tree": snapshot.root_tree,
        "content_fingerprint": snapshot.content_fingerprint,
    });
    Ok(format!("{report}\n").into_bytes())
}

fn run(args: &[&str]) -> Result<Option<Vec<u8>>> {
    Ok(Some(match args {
        ["verify", home] => {
            let done = Store::open(Path::new(home))?.verify()?;
            let report =
                json!({"snapshots": done.snapshots, "trees": done.trees, "blobs": done.blobs, "purged": done.purged});
            format!("{report}\n").into_bytes()
        }
        ["files", home, snapshot] => {
            let files = Store::open(Path::new(home))?.files(snapshot)?;
            let files = files.into_iter().map(|(path, entry)| (path, entry.into())).collect();
            (codec::canonical_json(&serde_json::Value::Object(files)) + "\n").into_bytes()
        }
        ["read", home, snapshot, path] => Store::open(Path::new(home))?.read(snapshot, path)?,
        ["write", home, snapshot, actor] => {
            let changes = serde_json::from_reader(io::stdin().lock())
                .map_err(|error| Error::Unsupported(format!("changes: {error}")))?;
            write(home, snapshot, actor, changes)?
        }
        _ => return Ok(None),
    }))
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let result = run(&args).and_then(|output| match output {
        Some(output) => io::stdout().write_all(&output).map(|()| true).map_err(Error::Io),
        None => Ok(false),
    });
    match result {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => {
            eprintln!("{USAGE}");
            ExitCode::from(2)
        }
        Err(error) => {
            eprintln!("{}", json!({"code": error.code(), "message": error.to_string()}));
            ExitCode::FAILURE
        }
    }
}
