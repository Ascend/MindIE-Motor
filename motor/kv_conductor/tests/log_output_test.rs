// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! Regression guard: conductor stdout must be plain UTF-8 when it is not a
//! terminal.
//!
//! Container stdout is collected verbatim by `show_log.sh` / `log_monitor.py`;
//! ANSI color escapes make the collected file look non-text/unreadable. The
//! startup log line therefore must not contain `ESC` bytes when stdout is a pipe.

use std::io::Read;
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::Duration;

/// Kill the child on drop so a failed assertion cannot leak a running server.
struct ChildGuard(std::process::Child);

impl Drop for ChildGuard {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

/// Read stdout until the first newline, or panic on timeout.
fn read_first_line(child: &mut std::process::Child) -> Vec<u8> {
    let mut stdout = child.stdout.take().expect("stdout is piped");
    let (tx, rx) = mpsc::channel::<Vec<u8>>();
    std::thread::spawn(move || {
        let mut buf = [0u8; 1024];
        loop {
            match stdout.read(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if tx.send(buf[..n].to_vec()).is_err() {
                        break;
                    }
                }
            }
        }
    });

    let mut line = Vec::new();
    while !line.contains(&b'\n') {
        let chunk = rx
            .recv_timeout(Duration::from_secs(10))
            .expect("kv-conductor produced no stdout within 10s");
        line.extend_from_slice(&chunk);
    }
    line
}

#[test]
fn stdout_is_plain_utf8_when_not_a_terminal() {
    let mut guard = ChildGuard(
        Command::new(env!("CARGO_BIN_EXE_kv-conductor"))
            .args(["--host", "127.0.0.1", "--port", "0"])
            .env("RUST_LOG", "info")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("failed to spawn kv-conductor"),
    );
    let line = read_first_line(&mut guard.0);
    drop(guard);

    assert!(!line.is_empty(), "expected the startup log line on stdout");
    let text = std::str::from_utf8(&line).expect("stdout must be valid UTF-8");
    assert!(
        !text.contains('\u{1b}'),
        "piped stdout must not contain ANSI escapes (collected logs stay plain UTF-8): {text:?}"
    );
}
