# Security

This server reads your email and can send mail as you, so security reports matter.

Please report vulnerabilities privately through GitHub's **Report a vulnerability** button on the Security tab, not in a public issue. Expect a reply within a few days.

Design notes:
- Mail's database and message files are opened read-only.
- Sending requires an explicit `confirm=true` after a draft has been shown, and the same draft is never sent twice.
- SMTP and IMAP connections use TLS with certificate verification.
- App-specific passwords are read from the macOS Keychain at send time and never written anywhere else.
