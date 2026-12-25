# Reporting a security problem

If you find a security problem in AUBG (the client, the API or the website), please tell
us privately. Do not open a public issue, and do not post it on Discord. Either:

- send an email to aubg@krafton.com with "Security" in the subject, or
- use **Report a vulnerability** on the Security tab of this repository on GitHub. Only
  you and the maintainers can read that report.

Say what you saw, where you saw it, and your client version (`aubg --version`).

Never send an API key. Name its `key_id` instead (`aubg me` shows it). If your own key may
have leaked, write to aubg@krafton.com from the email address of your request: we send a
new key to that address and stop the old one
([Lost your key?](docs/api.md#verified-email)).

The [Terms of Service](https://aubg.krafton.ai/terms/) apply: please do not test the live
service for weaknesses. Tell us what you came across.
