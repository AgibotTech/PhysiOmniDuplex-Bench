# Security Policy

## Reporting a vulnerability

Please do **not** open a public issue for security problems (for example, a code path that could
leak API keys into logs or artifacts).

Report privately to **<security contact e-mail>**. We aim to acknowledge reports within 72 hours.

## Scope notes

- API keys and endpoints are read from `.env` / environment variables and must never be written to
  artifacts. Secret-like fields are redacted from raw protocol event logs
  (`agibot/core/raw_events.py`), and provider error messages that may echo a key are scrubbed
  (`docs/principles/PROTOCOL_FACTS.md`, F26). If you find a path where a credential still reaches
  `output/`, please report it.
- Run artifacts under `output/` contain the audio/video you feed in and the systems' replies.
  Treat them with the same care as your input data.

## Supported versions

| Version | Supported |
| --- | --- |
| 1.0.x | Yes |
| < 1.0 | No |
