use std::io::Write;
use std::path::Path;
use std::process::ExitCode;

use serde_json::json;
use tri_store::{codec, Error, Result, Store};

const USAGE: &str = "usage: tri-store verify <home>
       tri-store files <home> <snapshot>
       tri-store read <home> <snapshot> <path>

Reads a store directly, with no access policy. For the store's owner only.";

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
        _ => return Ok(None),
    }))
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let result = run(&args).and_then(|output| match output {
        Some(output) => std::io::stdout().write_all(&output).map(|()| true).map_err(Error::Io),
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
