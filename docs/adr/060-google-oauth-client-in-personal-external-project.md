# ADR-060: The Google OAuth client lives in an External project on the owner's personal account

- Status: accepted
- Date: 2026-11-09
- Spec: docs/specs/google-workspace-connect

## Context
Recall reads a Google Workspace account (the Робота fund's mailbox, calendar and Drive) over read-only OAuth.
The plan assumed an **Internal** consent screen in a project owned by the Workspace org. The live probe on
2026-11-09 found project creation refused for the Робота account, verbatim:

> Google Cloud Platform service has been disabled. Please contact your administrator to turn the service on in the Google Workspace Admin console.

## Options
- Internal user type in a Робота-org project: unavailable (Cloud disabled for the account).
- Ask the fund's admin to enable Cloud: the owner does not know who the admin is.
- External project on the owner's personal Google account, the work address as a test user: chosen by the owner.

## Decision
The OAuth client is a **Desktop app** client in project `recall-connector-514217` on the personal account, consent
screen External / Testing, the Робота address listed as a test user. The probe passed: the fund did not block
the app, the loopback redirect `http://127.0.0.1:5050/connect/google/callback` (with a path) was accepted, and
Gmail, Calendar and Drive calls returned 200.

## Consequences
- Consent shows "Google hasn't verified this app", and the scope checkboxes start unticked (the guide says to tick all).
- While in Testing, refresh tokens expire after 7 days; Recall raises `GOOGLE_REAUTH_REQUIRED`. Publishing the app
  removes the expiry and keeps the warning. Owner chose to publish (2026-11-09): status "In production",
  unverified, branding links point at the public repo (authorized domain github.com).
- The project and each sign-in are visible in the fund's admin audit log, and the admin can block the app (accepted by the owner).

## Revisit when
The fund's admin enables Google Cloud (Internal becomes possible), or the owner decides publish versus weekly re-consent.
