use std::fmt;

/// `code` matches the diagnostic codes in `contracts/v0/diagnostic.json`
/// where Python reports the same failure.
#[derive(Debug)]
pub enum Error {
    /// The object does not exist, or its content file is gone.
    NotFound(String),
    /// Garbage collection removed the content.
    Purged(String),
    /// Stored bytes do not decode, or do not match their digest.
    Corrupt(String),
    /// A path that cannot be stored, or would be both a file and a directory.
    InvalidPath(String),
    /// A valid request that this layer does not handle.
    Unsupported(String),
    Io(std::io::Error),
    Sqlite(rusqlite::Error),
}

pub type Result<T> = std::result::Result<T, Error>;

impl Error {
    pub fn code(&self) -> &'static str {
        match self {
            Error::NotFound(_) => "path_not_found",
            Error::Purged(_) => "content_purged",
            Error::Corrupt(_) => "corrupt",
            Error::InvalidPath(_) => "invalid_path",
            Error::Unsupported(_) => "unsupported",
            Error::Io(_) => "io",
            Error::Sqlite(_) => "sqlite",
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::NotFound(what) => write!(f, "not found: {what}"),
            Error::Purged(what) => write!(f, "removed by garbage collection: {what}"),
            Error::Corrupt(what) => write!(f, "corrupt: {what}"),
            Error::InvalidPath(what) => write!(f, "invalid path: {what}"),
            Error::Unsupported(what) => write!(f, "unsupported: {what}"),
            Error::Io(error) => error.fmt(f),
            Error::Sqlite(error) => error.fmt(f),
        }
    }
}

impl std::error::Error for Error {}

impl From<std::io::Error> for Error {
    fn from(error: std::io::Error) -> Self {
        Error::Io(error)
    }
}

impl From<rusqlite::Error> for Error {
    fn from(error: rusqlite::Error) -> Self {
        Error::Sqlite(error)
    }
}
