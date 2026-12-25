//! Reads Tri stores without Python.
//!
//! This layer applies no access policy: it returns private and secret-like
//! paths like any other. Callers must decide visibility before using it.

pub mod codec;
mod error;
mod store;

pub use error::{Error, Result};
pub use store::{Store, Verified};
