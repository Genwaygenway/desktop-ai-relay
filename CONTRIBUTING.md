# Contributing to Desktop AI Relay

Thank you for your interest in contributing!

## Development Setup

```bash
python3 -m pip install 'websocket-client>=1.8,<2'
make build
make test
make audit-privacy
```

## Adding a New Client Adapter

1. Keep transport logic strictly loopback-only (`127.0.0.1`) or OS-native accessibility with readback verification.
2. Separate `before_input` failures from post-submit ambiguity (`pressed` / `outcome_unknown`).
3. Never hardcode personal usernames, private IPs, or local volume paths; read all deployment settings from `config.py`.
4. Add deterministic unit tests (mocking UI/CDP/SSH transports) covering:
   - Pre-input fallthrough
   - Post-input no-resend guarantee
   - Lock isolation and idle cleanup

## Pull Request Checklist

- [ ] `make test` passes with zero failures or skipped assertions.
- [ ] `make audit-privacy` passes (zero personal paths/hostnames/secrets in tracked files).
- [ ] On macOS, `make build` compiles `bridge.swift` cleanly and `./bridge --test-reply-markers` exits `0`.
- [ ] Documentation (`README.md`, `config.example.json`) is updated if new config keys are introduced.
