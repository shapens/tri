//! Reads and writes Tri stores without Python.
//!
//! This layer applies no access policy: it returns private and secret-like
//! paths like any other, and writes for whichever actor it is given. Callers
//! must decide what an actor may see and change before using it.

pub mod codec;
mod error;
mod store;
mod tree;
mod write;

pub use error::{Error, Result};
pub use store::{Store, Verified};
pub use tree::Changes;
pub use write::{Blob, Snapshot, Transaction, TreeId, Writer};
