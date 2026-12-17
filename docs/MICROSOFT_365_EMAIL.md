# Microsoft 365 incoming mail

Microsoft 365 mailboxes are polled in the background and turned into tickets. They are not a normal mailbox. Microsoft has disabled basic authentication (the email address and a password) for IMAP and POP on Exchange Online, so Microsoft 365 accounts sign in with OAuth 2.0.

Password sign-in is not offered for Microsoft 365. A mailbox that was saved with only a password shows **Reconnect with Microsoft** and is skipped until an admin signs in. IMAP, POP and Gmail accounts are unchanged.

Outgoing SMTP for Microsoft 365 is not part of this. See the end of this page.

## What an admin does

1. Email settings → Email Accounts → Add Email Account.
2. Choose **Microsoft 365**, enter the account name, the mailbox address, and the project.
3. Click **Sign in with Microsoft**, sign in as that mailbox, and accept the consent screen. The server remembers that attempt for 15 minutes (including across a restart).
4. The mailbox is saved. Polling uses IMAP on `outlook.office365.com:993` with XOAUTH2.

That works for a mailbox in any organisation, using one Azure app registered for this server (below). A company that wants its own app can open **Optional: this company's own Azure app**, enter that app's client ID and secret (and tenant ID if the app is single-tenant), then click Sign in with Microsoft.

If Microsoft later revokes the consent, or the refresh token expires, the account shows **Reconnect with Microsoft**. The Test button says the same thing. Polling skips the account instead of failing the whole mail run. Click **Reconnect with Microsoft** and consent again.

### Shared mailboxes

A shared mailbox often cannot complete Sign in with Microsoft as itself. Use **Advanced: Azure app-only sign-in** on that account: Directory (tenant) ID, Application (client) ID and client secret, then Add account (or Save). That uses the client-credentials flow and the application permission `IMAP.AccessAsApp`, not the server-wide delegated app. Setup for that app is further down.

## 1. Register the Azure app (delegated, multi-tenant)

Do this once for the server. Sign in to the [Azure portal](https://portal.azure.com) as someone who can register applications.

1. **Microsoft Entra ID** → **App registrations** → **New registration**.
2. Name: `CEM incoming mail` (anything you will recognise).
3. Supported account types: **Accounts in any organizational directory (Any Microsoft Entra ID tenant — Multitenant)**.
   Do not choose personal Microsoft accounts. Microsoft 365 mailboxes are work or school accounts.
4. Redirect URI: platform **Web**, and the URI this server actually uses.

   The Super Admin console shows the exact value under **Microsoft 365 sign-in**. It is:

   `https://<APP_DOMAIN>/web/admin/email-accounts/microsoft/callback`

   when `APP_HTTPS_ONLY` is true, and `http://` when it is false. It must match character for character, including `http` vs `https` and any trailing path. There is no trailing slash.

   Example for this deployment when HTTPS is on:

   `https://tickets.hubconnect.co.za/web/admin/email-accounts/microsoft/callback`

   A local server uses:

   `http://localhost:8000/web/admin/email-accounts/microsoft/callback`

   Register every URI you will use (production and localhost) as separate Web redirect URIs on the same app.
5. Register. Copy the **Application (client) ID**.

### Client secret

1. The app → **Certificates & secrets** → **New client secret**.
2. Copy the secret **Value** immediately (not the Secret ID). It is shown only once.

### API permissions

1. **API permissions** → **Add a permission**.
2. **APIs my organization uses** → search **Office 365 Exchange Online** → **Delegated permissions**.
3. Enable **IMAP.AccessAsUser.All** (`https://outlook.office.com/IMAP.AccessAsUser.All`).
4. Add a permission → **Microsoft Graph** → **Delegated permissions** → enable **openid**, **email** and **offline_access**.
   `offline_access` is what lets the server refresh tokens after the admin closes the browser. Without it, every mailbox would need to sign in again within an hour.
5. **Grant admin consent** for your own tenant if you are connecting mailboxes in the same tenant as the app registration. The button is on the API permissions page.

Microsoft 365 accounts in this app use IMAP only. Do not add POP permissions unless you have a separate need. POP is not used for the Microsoft 365 mail type.

### Where the client ID and secret go

Either place works. If both are set, the Super Admin console wins.

- Super Admin console → **Microsoft 365 sign-in** → Application (client) ID and client secret → Save. The secret is encrypted in `server_settings.json` (next to the database, not in git).
- Or the environment (`.env` or the service):

  ```
  MS365_OAUTH_CLIENT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
  MS365_OAUTH_CLIENT_SECRET=the-secret-value
  ```

  Leave `MS365_OAUTH_REDIRECT_URI` empty unless the public URL is not `{scheme}://APP_DOMAIN`. If you set it, register that exact URI in Azure and restart.

Restart the service after changing environment variables. A secret saved on the Super Admin console is picked up without a restart.

### Is tenant admin consent required?

Yes, the first time, for each organisation whose mailbox you connect, unless that tenant already allows users to consent to `IMAP.AccessAsUser.All` (most do not).

- If the person who clicks Sign in with Microsoft is allowed to consent, the consent screen is enough.
- If the tenant blocks user consent, a Microsoft 365 admin of **that** tenant must consent. They can click Sign in with Microsoft themselves, or open this URL (replace the client ID, and optionally `organizations` with their tenant ID):

  `https://login.microsoftonline.com/organizations/v2.0/adminconsent?client_id=YOUR_CLIENT_ID&scope=https://outlook.office.com/IMAP.AccessAsUser.All offline_access openid email&redirect_uri=YOUR_REDIRECT_URI`

  Use the same redirect URI registered on the app.

### Enable IMAP on the mailbox

OAuth does not bypass the mailbox's IMAP switch. In the Microsoft 365 admin center: the user → **Mail** → **Manage email apps** → **IMAP** enabled. In Exchange Online PowerShell:

```powershell
Set-CASMailbox -Identity mailbox@contoso.com -ImapEnabled $true
```

## 2. App-only sign-in (shared mailboxes)

Use a separate app registration when you can, single-tenant, in the customer's tenant. (A multi-tenant app-only grant is easy to get wrong.)

1. **App registrations** → **New registration**. Supported account types: **this organizational directory only**. No redirect URI is required for client credentials.
2. **Certificates & secrets** → new client secret → copy the Value.
3. **API permissions** → **Add a permission** → **APIs my organization uses** → **Office 365 Exchange Online** → **Application permissions** → **IMAP.AccessAsApp**.
4. **Grant admin consent** for the tenant. The permission must show as granted. Delegated `IMAP.AccessAsUser.All` does not replace this.
5. Copy the **Application (client) ID** and the **Directory (tenant) ID** from the app's Overview page.
6. The service principal's **Object ID** is not the app registration's Object ID. **Enterprise applications** → open this app → copy **Object ID**.

Exchange Online must know that service principal, and the mailbox must grant it access. In Exchange Online PowerShell (install `ExchangeOnlineManagement` once):

```powershell
Install-Module -Name ExchangeOnlineManagement -Scope CurrentUser
Connect-ExchangeOnline

# AppId = Application (client) ID
# ServiceId = Enterprise application Object ID (the service principal)
New-ServicePrincipal -AppId "<APPLICATION_CLIENT_ID>" -ServiceId "<ENTERPRISE_APP_OBJECT_ID>" -DisplayName "CEM incoming mail"

Add-MailboxPermission -Identity "shared@contoso.com" -User "<ENTERPRISE_APP_OBJECT_ID>" -AccessRights FullAccess

Set-CASMailbox -Identity "shared@contoso.com" -ImapEnabled $true
```

On the email account, open **Advanced: Azure app-only sign-in**, enter the tenant ID, client ID and client secret, and save. Leave Sign in with Microsoft unused for that account. Saving app-only details replaces a previous Sign in with Microsoft grant on that same account.

`New-ServicePrincipal` fails with "already exists" when Exchange already has it. Continue from `Add-MailboxPermission`.

## 3. A company using its own delegated app

Same registration steps as section 1, either multi-tenant or single-tenant. On the email account, **Optional: this company's own Azure app**: client ID, client secret, and the tenant ID when the app is single-tenant. Then **Sign in with Microsoft**. Those values are stored on that account only. Other companies keep using the server app.

## Deploying this change

On the server, from the app directory:

```bash
git pull
sudo systemctl restart crm-backend
```

Restarting adds the new database columns (`ms365_refresh_token`, `ms365_needs_reconnect`, `ms365_oauth_tenant_id`, `ms365_oauth_client_id`, `ms365_oauth_client_secret`). No separate migration command.

A pull and restart do **not**:

- Create the Azure app registration, the redirect URI, or the API permissions.
- Set `MS365_OAUTH_CLIENT_ID` and `MS365_OAUTH_CLIENT_SECRET`, or the same values on the Super Admin console.
- Reconnect mailboxes that were saved with a password. Those show **Reconnect with Microsoft** until someone consents. App-only accounts that already have tenant, client ID and secret keep working.
- Enable IMAP on the mailbox.

Check the redirect URI on the Super Admin page after restart. If the site is HTTPS but the URI shown is `http://`, set `APP_HTTPS_ONLY=true` (and restart) or set `MS365_OAUTH_REDIRECT_URI` to the `https://` URI and register that.

## Outgoing SMTP

Not changed. Outgoing mail still uses the SMTP host, username and password on Email Settings. Microsoft is also turning off basic authentication for SMTP. Where SMTP AUTH is still enabled on the mailbox, `smtp.office365.com` port 587 with that password can keep working. Where it is not, sending as the Microsoft 365 mailbox needs a later change: add the delegated scope `https://outlook.office.com/SMTP.Send`, ask the admin to consent again, and authenticate SMTP with XOAUTH2 using the same refresh token. That is not implemented.
