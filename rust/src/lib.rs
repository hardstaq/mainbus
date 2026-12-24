//! MainBus's own long-running components (ADR-0033): the MainBus UI
//! (`src/bin/mainbus-ui.rs`), the VPN leavers job
//! (`src/bin/vpn-leavers.rs`) and the CI runner spawner
//! (`src/bin/runner-spawner.rs`), and what they share. Plain, synchronous
//! code: one thread per connection, no async runtime.
//!
//! The modules, from the bottom up:
//!
//! - `clock`, `form`, `flags`, `log`: dates, URL encoding, Go-style flags
//!   and JSON log lines, written here instead of pulling a crate each.
//! - `http`: the small HTTP/1.1 server both ports of the UI run on.
//! - `client`: outbound HTTPS (ureq and rustls) with the roots each caller
//!   trusts.
//! - `oidc`: the sign-in through authentik.
//! - `customer`: customer namespaces (the rules, the files, Forgejo, Flux).
//! - `backups`: self-service backups, with the person's own Kubernetes token.
//! - `ui`: the UI's pages, cookies and metrics.
//! - `leavers`: the VPN leavers rules and their authentik and wg-portal clients.
//! - `ci`: the CI runner spawner, its Forgejo and Kubernetes calls and the
//!   job pod it creates.
#![forbid(unsafe_code)]

pub mod backups;
pub mod ci;
pub mod client;
pub mod clock;
pub mod customer;
pub mod flags;
pub mod form;
pub mod http;
pub mod leavers;
pub mod log;
pub mod oidc;
pub mod ui;

#[cfg(test)]
pub mod testing;
