// Keep the cases independently runnable, but compile/link the shared mock
// HTTP stack once and allow Cargo's harness to run suites concurrently.
mod auth;
mod common;
mod lifecycle;
mod proxy;
mod stats;
mod tls;
