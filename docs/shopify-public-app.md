# Shopify public app

One Shopify app that sellers install on their own store from Shopify, instead of creating a custom
app and pasting its credentials. The seller approves the access Shopify shows on its own consent
screen and never sees a secret. This is an addition: a store connected with a custom app keeps
working untouched, and so does a store connected with Connect to Shopify before this was configured.

## What the site needs

Set in the site's configuration (never per store, never in git). Nothing below is active on a site
that does not set the first two:

- `shopify_oauth_client_id` and `shopify_oauth_client_secret`: the app's credentials from the
  Partner Dashboard.
- `shopify_oauth_expiring`: set to `1`. A public app may not hold a permanent token, so the install
  asks Shopify for an expiring one. Without it the install asks for the permanent kind, as before.
- `shopify_oauth_scopes`: what the install requests. It must be the same list as `scopes` in the
  app's configuration file (`shopify-app/shopify.app.toml.example`). Where unset, the install
  requests the default in `shopify/auth.py`.
- `shopify_oauth_redirect_uri` (optional): the callback address when it differs from the site's own.

One app has one application URL and one webhook address, so one site serves it, and every store that
installs the app is connected on that site. Other sites keep using custom-app connections.

## Tokens

The expiring offline token lasts an hour and comes with a refresh token, kept encrypted on the
store's Shopify Connection. `shopify/sync_jobs.py` refreshes it once it is within ten minutes of
expiring, and a 401 during a sync refreshes it too (`shopify/auth.py` routes a store connected
through the app to `shopify/oauth.py::refresh_oauth_token`). Every refresh returns a new refresh
token, which replaces the stored one. A refused refresh (expired, revoked, or the app was
uninstalled) marks the connection as needing a reconnect. A store holding a permanent token has no
expiry recorded and is never refreshed; it keeps working until Shopify stops accepting it and is
then reconnected.

## Privacy webhooks and uninstall

`api/compliance.py` receives `customers/data_request`, `customers/redact`, `shop/redact` and
`app/uninstalled` for every store, signed with the app's secret. A bad or missing signature is
answered 401. A good one is answered 200 and handled in the background:

- the three privacy topics each write a High priority task for the site's administrators, with the
  ids Shopify sent and no personal details. Shopify allows 30 days to act.
- `app/uninstalled` disables the store's connection and marks it as needing a reconnect.

What is erased for a customer or a store is decided by a person, because the accounting records
must keep what the law requires them to keep.

## Configuration file

`shopify-app/shopify.app.toml.example` holds the app's configuration: redirect URL, scopes and the
webhooks above. Shopify's review reads the privacy webhooks from the deployed configuration, so they
are declared there and deployed with the Shopify CLI.

## Installing from Shopify

A seller installs the app from Shopify (the App Store listing or the install link). Shopify shows its
own consent screen for the scopes in the configuration file and then opens the app at `/shopify-app`
inside the admin; the app never asks for the store's address.

- The page loads App Bridge and sends the ID token it issues to `api.embedded.open_app`.
- The ID token is checked with the app's client secret (signature, expiry, audience, issuer and
  destination) before anything is read, and the answer is only ever about the store the token names.
  It is sent in the request body because an `Authorization` header would be read by the framework as
  an API login.
- The first open trades the ID token for the store's expiring offline token (token exchange) and keeps
  it on a Shopify Connection for the store, switched off for sync like every connection made with
  Connect to Shopify: an administrator completes it on the site. Opening the app again, or
  reinstalling it, reuses that connection. A lock stops two simultaneous opens creating two. A store
  that already has a working connection, whichever way it was made, is not changed.
- The page is served by its own page renderer so it can send `frame-ancestors` for the Shopify admin.
  It answers only on a site with the app's credentials set; elsewhere the path stays a 404. The
  framework caches the list of page renderers, so clear the site's cache after deploying.
- The application URL must be on a host that sends every path to Frappe. Where a frontend owns the
  main host and only `/api` is passed through, `/shopify-app` would reach the frontend and answer 404:
  use the host Frappe is served on. The page calls `/api/method/...` on its own host, so that host
  must route `/api` to Frappe too.

## Before submitting

- The Partner account's identity is verified.
- Protected customer data access is requested for what the connector reads from orders.
- A privacy policy URL and a support address are public.
- A screencast of install, use and uninstall, and test credentials that stay valid after the listing
  is published.
