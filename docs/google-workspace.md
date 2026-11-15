# Google Workspace account (OAuth, read-only)

Recall can read a Google account's mail (Gmail labels you enable), its primary calendar and its
Drive documents through one Google sign-in, without an administrator's rights. The sign-in is the
OAuth flow: Google gives Recall a refresh token, Recall keeps it in the Windows credential store and
never writes it to the database, `.env`, logs or MCP. Recall asks Google for read-only access only.

The Recall side (Settings → Google) is built by the `google-workspace-connect` spec. The steps below
are the Google side; they were confirmed on 2026-11-09 with a Workspace account that did not allow
Google Cloud, which is the case this guide starts from.

## 1. Create a Google Cloud project

1. Open the Google Cloud console (`console.cloud.google.com`) and sign in.
2. Open the project picker at the top and choose **New project**. Any name works, for example
   `Recall connector`. Note the project ID; you will see it in the consent screen later.

### If the work account says Google Cloud is disabled

A Workspace organisation can switch Google Cloud off for its users. Then project creation fails with:

> Google Cloud Platform service has been disabled. Please contact your administrator to turn the
> service on in the Google Workspace Admin console.

Do not ask the administrator to change this for you; you do not need it. Instead:

1. Create the project on a **personal** Google account (your own address, not the work one).
2. Use the **External** user type (section 2) on that project.
3. Add the work address as a **test user** of the consent screen.
4. Sign in with the work account when you connect. The work account consents to the personal
   project; the project lives on your personal account.

## 2. Configure the consent screen (user type)

In the project, open the Google Auth Platform (the OAuth consent screen) and choose the user type.

- **Internal**: choose the option named like `Internal` when it is offered. It appears only when the
  account belongs to a Workspace organisation that allows Google Cloud. Internal apps are not verified
  by Google, all users of the organisation can sign in, and the refresh token does not expire after
  7 days. This is the best case.
- **External**: when Internal is not offered, choose `External`. The refresh token of a
  **Testing** External app expires after **7 days**, so Recall has to be connected again every week
  (section 8). To escape the 7-day expiry the app must be **published** (section 3).

Fill in the app name and support e-mail; they are shown on the consent page.

## 3. Publish the app (External only)

The owner's choice (2026-11-09, ADR-060): **publish the app**. On the Audience page press `Publish app`
and confirm. Google first asks for the Branding page to be complete: an application home page and a
privacy policy link on an authorized domain (Recall's public repository on `github.com` is enough).

- A grant made after publishing does not expire after 7 days.
- A grant made while the app was still in **Testing** keeps its 7-day expiry: connect the account once
  more after publishing (section 6).
- The app stays unverified: every sign-in shows a warning, and Google caps it at 100 users, which does
  not matter for one personal setup. Google's consent page also says that without verification "some of
  this app's access to your data may be lost"; if that happens Recall reports `GOOGLE_REAUTH_REQUIRED`.

## 4. Enable the APIs

In the project, open **APIs & Services → Library** and enable all three:

- Gmail API
- Google Calendar API
- Google Drive API

Recall calls only these three APIs.

## 5. Create the OAuth client

1. Open **APIs & Services → Credentials → Create credentials → OAuth client ID**.
2. Application type: **Desktop app**. Name it, for example `Recall`.
3. Copy the **Client ID** (it ends with `.apps.googleusercontent.com`) and the **Client secret**.

Google treats a Desktop client's secret as non-secret, but Recall stores it like a password anyway.
If the secret is no longer shown later (Google hides an old secret), open the client and use the option
named like `Add secret` to create a new one; the old one keeps working until you delete it. A client
holds at most **two** secrets: with two present, `Add secret` does nothing, so disable and delete an
unused one first.

The redirect Recall uses is:

```
http://127.0.0.1:5050/connect/google/callback
```

`5050` is the port Recall serves on; it is the port in the address bar of the Recall window. A Desktop
client accepts this loopback address with a path, which was confirmed on 2026-11-09.

### Fallback: Web application client

Use this only if Google ever refuses the Desktop client on that redirect. Create the OAuth client with
type **Web application** instead, and under **Authorized redirect URIs** add the exact address above,
`http://127.0.0.1:5050/connect/google/callback`. Google allows plain `http` on `127.0.0.1` for a Web
application. Recall's code is the same for both client types.

## 6. Connect in Recall

1. In Recall open **Settings → Google** and press **Connect**.
2. Recall opens a one-time local page in your browser. The link works for **10 minutes** and for
   **three** wrong attempts; after that it is dead and you press Connect again.
3. On the page paste the **Client ID** and the **Client secret** from section 5. Recall stores them in
   the Windows credential store under `Recall Google`.
4. Press the button to continue. Google's consent page opens. Sign in with the account you want to
   connect (for the external case, the work address added as a test user).
5. On the consent page:
   - You will see **"Google hasn't verified this app"**. For a published unverified app press
     `Advanced`, then `Go to Recall connector (unsafe)`; while the app is in Testing the button is
     `Continue`.
   - The scope checkboxes start **unticked**. **Tick all of them**: Gmail (read-only), Calendar
     (read-only) and Drive (read-only). If any stays unticked Recall refuses the grant with
     `GOOGLE_ACCESS_DENIED`, and you repeat this step.
6. Google sends you back to `http://127.0.0.1:5050/connect/google/callback`. Recall exchanges the code,
   and the account appears in Settings → Google under its e-mail address.

## 7. What Recall reads after connect

Defaults after a successful connect, per account:

- **Gmail**: `INBOX` is enabled at the first connect (Claude enrichment off); every other label starts
  disabled, enable it on the Mail screen. A reconnect never re-enables a label you turned off. While Recall runs, enabled labels are checked for new messages. The first sync of
  a newly enabled label reaches back up to 12 months.
- **Calendar**: the primary calendar is connected and enabled from the moment of connect. Events from
  30 days back to 30 days ahead are kept, with their attendees, the same way as an ICS calendar.
- **Drive**: **off**. Turn it on per account in Settings → Google. Once on, Recall takes files modified
  in the last 30 days that the account can read, including shared drives. Google Docs and Slides are
  read as text, Sheets as `.xlsx`, other Google-native files are skipped, and ordinary files are read
  when their type is one the document parser accepts. Files over 25 MB are skipped. Passwords and
  tokens labelled in the text are masked before anything is written to disk.

Recall syncs only while it is running. Nothing is sent back to Google: no mail is sent, no calendar
event is created or changed, no Drive file is edited.

## 8. The 7-day rule and re-authentication

For an External app in **Testing**, Google expires the refresh token after **7 days**. When that
happens, or when the token is revoked, Recall:

- stops polling that account,
- marks the account with the error `GOOGLE_REAUTH_REQUIRED`,
- shows a hint in Settings → Google.

To fix it, press **Connect** for that account again and repeat section 6, step 5 (tick all three
scopes). Already synced mail, events and documents stay. A published or Internal app does not
expire this way, so `GOOGLE_REAUTH_REQUIRED` then means the token was revoked or the app was blocked
(section 9).

## 9. What the fund's administrator sees and can do

- **Visibility.** The Google Cloud project and the consent of each connected user appear in the
  organisation's admin audit log. An administrator can see that the app was authorised and by whom.
- **Blocking.** A Workspace administrator can block any OAuth app at any time through the third-party
  app access controls. The policy for apps the organisation has not configured is set per tenant. When
  the app is blocked, the refresh fails and Recall reports `GOOGLE_REAUTH_REQUIRED`; reconnecting is
  then refused until the block is lifted.
- **What the administrator cannot see.** The mail and calendar contents, and the archive in Recall.
  Recall's copy of the data stays on your machine.

## 10. Disconnect

In Settings → Google, press **Disconnect** on the account. Recall:

- stops syncing that account,
- deletes the refresh token from the Windows credential store and revokes it at Google when it can
  (best effort; if Google is unreachable the token is still removed locally).

Disconnect is soft: the mail, calendar events and documents already in the archive **stay**. Connecting
the same address again replaces the token and resumes the sync.

## What is requested, in short

Only read-only access is requested, plus the basic `openid` and `email` scopes that identify the
account:

- `https://www.googleapis.com/auth/gmail.readonly`
- `https://www.googleapis.com/auth/calendar.readonly`
- `https://www.googleapis.com/auth/drive.readonly`

If Recall ever asks for a scope that is not on this list, do not tick it; report it.
