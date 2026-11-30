# CloudPanel nginx Vhost Templates

> Part of the [scripts](../README.md) collection.

Ready-to-use **nginx vhost templates** for sites served by [CloudPanel](https://www.cloudpanel.io/) — static HTML/SPA, generic PHP-FPM applications, WordPress/WooCommerce and reverse proxies. They are hardened variants of CloudPanel's own templates: every file keeps CloudPanel's `{{…}}` template placeholders so CloudPanel can still render it, and every file leans on the `global_settings` / `security_headers` includes written by [`cloudpanel-fix.sh`](../linux-scripts/cloudpanel-fix.sh).

What the templates add on top of the stock vhosts:

- **HTTP/2 + HTTP/3** — `listen 443 ssl` and `listen 443 quic` on IPv4 and IPv6, `http2 on` and `http3 on`.
- **Security headers by inclusion** — `include /etc/nginx/global_settings;` (which itself includes `/etc/nginx/security_headers`) instead of duplicated `add_header` lines per site.
- **Let's Encrypt / ACME friendly** — a `/.well-known/` location with `auth_basic off` and `allow all` in every template, so HTTP-01 validation never hits a password prompt or a proxy rewrite.
- **Static-asset caching** — 30-day `expires` plus `Cache-Control: max-age=2592000, public, no-transform` and `access_log off` on hashed assets.
- **Per-application hardening** — PHP execution blocked outright on static sites, and blocked under `wp-content/uploads/` on WordPress.

---

## 📋 Templates

| # | File | Target site type | CloudPanel *Add Site* equivalent |
|---|------|------------------|----------------------------------|
| 1 | [`default-static.example`](../cloudpanel-nginx-vhost/default-static.example) | Static HTML sites, SPAs (React, Vue, Angular, Svelte) | *Static HTML Site* |
| 2 | [`default-php.example`](../cloudpanel-nginx-vhost/default-php.example) | Generic PHP-FPM applications (Laravel, Symfony, Slim, Yii, …) | *PHP Site* |
| 3 | [`default-wordpress.example`](../cloudpanel-nginx-vhost/default-wordpress.example) | WordPress and WooCommerce, incl. multisite subdirectory | *WordPress Site* |
| 4 | [`default-reverse.example`](../cloudpanel-nginx-vhost/default-reverse.example) | Reverse proxies: Node.js, Python, containers, Varnish-backend apps | *Reverse Proxy* / *Node.js* / *Python* site |

All four share the same skeleton, so they can be swapped without relearning the file.

---

## 🧱 Common structure

Every template is made of the optional `www` redirect block plus one main `server` block.

| Block | Purpose |
|-------|---------|
| `### BEGIN Only needed for environment with more than one server_name` … `### END` | First `server` block: matches `www.<domain>` and returns `301` to the apex. **Delete it** when the site is defined on a single name, or when CloudPanel already generated the redirect — two blocks with the same `server_name` make nginx log `conflicting server name … ignored` and keep only the first one. |
| `listen 443 quic; listen 443 ssl;` (plus `[::]` variants) | Serves HTTPS over TCP (HTTP/1.1, HTTP/2) and UDP (HTTP/3) on IPv4 and IPv6. Requires a build with `--with-http_v3_module`, and UDP/443 open in every firewall in front of the server. |
| `http2 on; http3 on;` | The nginx 1.25.1+ directives that enable HTTP/2 and HTTP/3 on those listeners. On older builds use `listen 443 ssl http2;` and drop the QUIC listeners and `http3 on`. |
| `{{ssl_certificate_key}}` / `{{ssl_certificate}}` | Filled in by CloudPanel with the site certificate pair (`/etc/nginx/ssl-certificates/<domain>.key` / `.crt`), which CloudPanel's renewal cron also rewrites. |
| `{{root}}` | Filled in with the site document root (`/home/<site-user>/htdocs/<domain>`). |
| `{{nginx_access_log}}` / `{{nginx_error_log}}` | Filled in with the site's `access_log` / `error_log` directives; CloudPanel's log viewer reads `/home/<site-user>/logs/`. |
| `{{settings}}` | CloudPanel's generated per-site settings block (HTTP→HTTPS redirect and other site-level options). Keep it — CloudPanel re-renders it from its own state. |
| `include /etc/nginx/global_settings;` | Pulls in the shared security headers plus the `/.well-known/` handlers (Nostr/`lnurlp`, `traffic-advice`, `security.txt`), hidden-file denial and the `xmlrpc.php` block. |
| `location /.well-known/ { auth_basic off; allow all; … }` | Keeps ACME challenges and other well-known endpoints reachable inside a password-protected or proxied site. |

> ⚠️ **Replace the example domain token.** The files are `.example` templates, so their `server_name` lines literally read `-default-static.example`, `www.-default-static.example`, `-default-php.example`, and so on — and the `301` target repeats the same token. Replace it with the real domain, or swap it for CloudPanel's `{{server_name}}` placeholder (the one CloudPanel's own templates use) so CloudPanel fills it in. A `server` block whose `server_name` does not match the request falls through to the default server, so the site silently answers from the wrong vhost.

---

## 📄 Template details

### [`default-static.example`](../cloudpanel-nginx-vhost/default-static.example)

**Use for:** plain HTML sites, documentation bundles, and single-page applications.

| Directive | Behaviour |
|-----------|-----------|
| `index index.html index.htm;` | Directory requests resolve to `index.html`, then `index.htm`. |
| `location / { try_files $uri $uri/ =404; }` | Default static behaviour: a missing file returns a real `404`. |
| `# try_files $uri $uri/ /index.html;` *(commented)* | **SPA fallback.** Uncomment it and comment the line above so client-side routes (React/Vue/Angular/Svelte history mode) are answered by `index.html` instead of `404`. |
| Asset regex location | Matches `css`, `js`, images, fonts, media, archives — **and `html`/`htm`**: re-includes `security_headers` (an `add_header` in a location discards inherited headers), adds `Access-Control-Allow-Origin: "*"`, `Cache-Control: max-age=2592000, public, no-transform`, `expires 30d`, and disables access/404 logging for assets. |
| `location ~ \.php$ { return 404; }` | **Security:** a static site can never execute PHP, even if an upload lands in the document root. |

> ⚠️ **HTML is cached for 30 days too** (the asset regex includes `html`/`htm`). That is fine for hashed/versioned bundles, but for hand-edited pages remove `html|htm` from the regex or lower `expires`, otherwise browser caches serve old markup for a month.

---

### [`default-php.example`](../cloudpanel-nginx-vhost/default-php.example)

**Use for:** framework and CMS applications served by PHP-FPM (Laravel, Symfony, Slim, Yii, CodeIgniter, Drupal, Joomla, …).

| Directive | Behaviour |
|-----------|-----------|
| `index index.php index.html index.htm;` | Directory requests resolve to the front controller first. |
| `location / { try_files $uri $uri/ /index.php?$args; }` | Front-controller pattern: existing files are served as-is, everything else is routed to `index.php` with the original query string. |
| Asset regex location | Same caching/CORS block as the static template, **without** `html`/`htm`, so dynamic responses are not cached. |
| `location ~ \.php$` | `try_files $uri =404` (never hands a missing script to PHP-FPM), `SCRIPT_FILENAME`, `HTTPS "on"`, `SERVER_PORT 443`, 300 s read/send timeouts, `fastcgi_pass 127.0.0.1:{{php_fpm_port}}`, `PHP_VALUE "{{php_settings}}"`. |
| `# location ~* ^/(uploads\|storage\|media)/.*\.php$ { deny all; }` *(commented)* | **Optional hardening:** blocks PHP execution in user-writable directories. Uncomment when the app never legitimately serves PHP from them. |
| `# add_header Cache-Control no-transform;` / `# client_max_body_size 256M;` *(commented)* | Escape hatches for apps that must stop proxy transforms or accept uploads larger than the global `64M` set in `nginx.conf`. |

> The regex locations are evaluated **in file order**, so keep the asset block above `location ~ \.php$`. Changing the PHP version in CloudPanel only changes `{{php_fpm_port}}` — the rest of the vhost survives a PHP upgrade.

---


### [`default-wordpress.example`](../cloudpanel-nginx-vhost/default-wordpress.example)

**Use for:** WordPress, WooCommerce and WordPress multisite (subdirectory) installs.

| Directive | Behaviour |
|-----------|-----------|
| `index index.php index.html;` | Front controller first, then a static index. |
| `location ~* ^/wp-content/uploads/.*\.php$ { deny all; }` | **Security:** no PHP from the uploads directory, so a planted webshell is never executed (`403`). |
| `# WordPress Multisite Subdirectory Rewrites` *(commented)* | The classic `rewrite /wp-admin$ …`, `/[_0-9a-zA-Z-]+(/wp-.*)` and `/[_0-9a-zA-Z-]+(/.*\.php)` rules; uncomment for **subdirectory** multisite. |
| `location / { try_files $uri $uri/ /index.php?$args; }` | Standard WordPress permalink front controller. |
| Asset regex location | Caching/CORS block; contains a commented multisite `rewrite … break;` that puts `/wp-content` back under the served path. |
| `location ~* ^/(wp-admin/.*\.php\|wp-login\.php)$` | Admin and login reach PHP-FPM with **3600 s** read/send timeouts, so plugin/theme updates, imports and backups do not die on a gateway timeout. |
| `location ~ \.php$` | Everything else: 300 s timeouts, same FastCGI headers and `{{php_settings}}`. |
| `xmlrpc.php` | Blocked globally by `global_settings` (`deny all`), not by this file — one place for the whole server. |

> ⚠️ The long `wp-admin`/`wp-login.php` timeout also keeps a slow brute-force connection alive longer. The `web-login` jail installed by [`fail2ban-setup.sh`](../linux-scripts/fail2ban-setup.sh) bans failed logins and is the intended complement.

---

### [`default-reverse.example`](../cloudpanel-nginx-vhost/default-reverse.example)

**Use for:** Node.js, Python, containers, or any HTTP application behind nginx.

| Directive | Behaviour |
|-----------|-----------|
| `location /.well-known/ { try_files $uri @reverse_proxy; }` | Serves ACME/well-known files from the site root when present and proxies the rest, so certificate renewal keeps working while the app owns the domain. |
| `location / { try_files $uri @reverse_proxy; }` | Static files present in `{{root}}` are served by nginx; everything else goes to the upstream. |
| `location @reverse_proxy` | The proxy target: `proxy_pass {{reverse_proxy_url}};` with `proxy_http_version 1.1`. |
| `Host`, `X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host`, `X-Forwarded-Server` | Standard forwarding headers, so the app builds absolute URLs and sees real client IPs (nginx `real_ip` is restored in `nginx.conf`). |
| `proxy_set_header Upgrade $http_upgrade;` / `Connection $connection_upgrade;` | WebSocket support. Needs the `map $http_upgrade $connection_upgrade` block in `http {}` — [`cloudpanel-fix.sh`](../linux-scripts/cloudpanel-fix.sh) writes it; without it nginx fails with `unknown "connection_upgrade" variable`. |
| `proxy_ssl_server_name on; proxy_ssl_name $host;` | Sends the public hostname as TLS SNI to an **HTTPS** upstream, so virtual-hosted upstreams serve the right certificate/site. Change `proxy_ssl_name` when the upstream expects its own hostname. |
| `proxy_pass_request_headers on;` | Forwards client headers (the `proxy_set_header` lines above still replace the ones they name). |
| `proxy_connect_timeout/proxy_send_timeout/proxy_read_timeout 900;` | 15-minute budget for slow imports, reports and long-polling endpoints. |
| `# proxy_buffering off; # proxy_cache off; # proxy_max_temp_file_size 0; # chunked_transfer_encoding on; # gzip off;` *(commented)* | **SSE and real-time streaming:** uncomment to stop nginx from buffering or compressing the event stream. |

> ⚠️ Do not leave `gzip` compressing a stream whose buffering you disabled unless the app also stops compressing per-event payloads — that combination breaks SSE clients.

---


## 🔤 CloudPanel template placeholders

These are **not** nginx variables — `{{…}}` is CloudPanel's own double-brace syntax — so they only work inside a CloudPanel vhost template. CloudPanel substitutes them when it renders `/etc/nginx/sites-enabled/<domain>.conf`.

| Placeholder | CloudPanel substitutes | Used by |
|-------------|------------------------|---------|
| `{{ssl_certificate_key}}` | `ssl_certificate_key /etc/nginx/ssl-certificates/<domain>.key;` | All templates |
| `{{ssl_certificate}}` | `ssl_certificate /etc/nginx/ssl-certificates/<domain>.crt;` | All templates |
| `{{root}}` | `root /home/<site-user>/htdocs/<domain>;` | All templates |
| `{{nginx_access_log}}` | `access_log /home/<site-user>/logs/nginx/access.log;` | All templates |
| `{{nginx_error_log}}` | `error_log /home/<site-user>/logs/nginx/error.log;` | All templates |
| `{{settings}}` | CloudPanel's generated per-site settings block | All templates |
| `{{php_fpm_port}}` | Port of the site's PHP-FPM pool (`127.0.0.1:<port>`) | `default-php`, `default-wordpress` |
| `{{php_settings}}` | `PHP_VALUE` overrides for the pool (memory limit, upload/post sizes, timezone, …) | `default-php`, `default-wordpress` |
| `{{reverse_proxy_url}}` | Upstream URL entered when the site was created (`http://127.0.0.1:<port>`) | `default-reverse` |

> **Never leave `{{…}}` in a rendered file.** Pasting a template straight into `/etc/nginx/sites-enabled/<domain>.conf` makes nginx fail with `unknown directive "{{ssl_certificate_key}}"`. Paste it into the CloudPanel **Vhost editor** instead, or replace the placeholders with real paths/ports when editing on disk.

---

## 🚀 Applying a template

### Option A — CloudPanel Vhost editor (recommended)

1. In CloudPanel, open **Sites** → *your site* → **Vhost**.
2. Replace the editor content with the template that matches the site type.
3. Keep every `{{…}}` placeholder intact, and replace the example domain token (`-default-static.example`, `-default-php.example`, `-default-wordpress.example`, `-default-reverse.example` — including the `www.` variants and the `301` target) with the real domain, or swap it for `{{server_name}}`.
4. Click **Save**. CloudPanel runs a syntax check and **reverts the file if nginx would fail**, so a bad paste cannot take the site down.
5. Verify the result (see below). Certificate renewals keep working because the placeholders stay in the template.

### Option B — on disk over SSH

```bash
# 1. Back up the rendered vhost
sudo cp /etc/nginx/sites-enabled/<domain>.conf /root/<domain>.conf.$(date +%Y%m%d%H%M%S).bak

# 2. Edit it, replacing every {{placeholder}} with the real value, e.g.
#    {{root}}                -> /home/<site-user>/htdocs/<domain>
#    {{ssl_certificate_key}} -> /etc/nginx/ssl-certificates/<domain>.key
#    {{ssl_certificate}}     -> /etc/nginx/ssl-certificates/<domain>.crt
#    {{php_fpm_port}}        -> port of the pool (ss -lntp | grep php)
#    {{reverse_proxy_url}}   -> http://127.0.0.1:3000
sudo nano /etc/nginx/sites-enabled/<domain>.conf

# 3. Validate and reload
sudo nginx -t && sudo systemctl reload nginx
```

> Editing the rendered file is a one-off: whenever CloudPanel re-renders that vhost from its template (site PHP version, certificate or settings change), your edits are lost. Put permanent changes in the Vhost editor/template.

---

## ✅ Verifying a vhost

```bash
# Syntax and the full include tree
sudo nginx -t
sudo nginx -T | grep -A20 'server_name <domain>'

# Security headers come from global_settings / security_headers
curl -sI https://<domain>/ | grep -Ei 'strict-transport|x-frame|x-content-type|referrer-policy|content-security-policy|alt-svc'

# HTTP/2 + HTTP/3 (curl built with HTTP/3 support)
curl -sI --http2 https://<domain>/ | head -1
curl -sI --http3 https://<domain>/ | head -1   # or https://http3check.net

# Static assets: 30-day cache and CORS
curl -sI https://<domain>/assets/app.js | grep -Ei 'cache-control|expires|access-control-allow-origin'

# Static / WordPress: PHP must not execute
curl -sI https://<domain>/wp-content/uploads/probe.php   # WordPress -> 403
curl -sI https://<domain>/index.php                      # static site -> 404

# Reverse proxy: forwarding headers and WebSocket upgrade
curl -sI https://<domain>/ | head -20
curl -sI -H 'Connection: Upgrade' -H 'Upgrade: websocket' https://<domain>/ws
```

Expected results:

| Check | Expected |
|-------|----------|
| `nginx -t` | `syntax is ok` / `test is successful` |
| `nginx -T` | Your `server_name <domain>` block appears in the **loaded** configuration (a vhost nginx never includes looks fine but does nothing) |
| Header check | `Strict-Transport-Security`, `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `Content-Security-Policy`, and `alt-svc: h3=":443"` on HTTP/3 builds |
| Asset check | `cache-control: max-age=2592000, public, no-transform`, `expires: … 30 days`, `access-control-allow-origin: *` |
| PHP probe | `403` on WordPress uploads, `404` on a static site |
| HTTP/3 | `HTTP/3 200` from `curl --http3`; a fallback to HTTP/2 means UDP/443 is blocked or the certificate is self-signed |

---


## 🩺 Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `nginx: [emerg] unknown directive "http3"` | nginx older than 1.25.0, or built without `--with-http_v3_module`. Check with `nginx -V 2>&1 \| tr ' ' '\n' \| grep http_v3`. Remove the `quic` listeners and `http3 on`, and use `listen 443 ssl http2;`. |
| `nginx: [emerg] invalid parameter "quic"` | Same as above: the build has no QUIC support. |
| `nginx: [emerg] unknown "connection_upgrade" variable` | The `map $http_upgrade $connection_upgrade { … }` block is missing from `http {}`. Run [`cloudpanel-fix.sh`](../linux-scripts/cloudpanel-fix.sh), or add the map inside `http {}` in `/etc/nginx/nginx.conf`. |
| `nginx: [emerg] open() "/etc/nginx/global_settings" failed` | `global_settings` / `security_headers` were never written. Run [`cloudpanel-fix.sh`](../linux-scripts/cloudpanel-fix.sh) — it creates both, with and without HTTP/3 support. |
| `nginx: [warn] conflicting server name "<domain>" on 0.0.0.0:443, ignored` | The optional `www` redirect block duplicates `server_name`. Delete the block CloudPanel already generated (or the one you added). |
| `nginx: [emerg] unknown directive "{{ssl_certificate_key}}"` | A raw template was pasted into `sites-enabled/` instead of the Vhost editor. Replace the placeholders with real values. |
| Site answers from the wrong vhost, or a `404` default page | `server_name` still holds the example token (`-default-static.example`, `www.-default-static.example`, …). Replace it with the real domain or `{{server_name}}`; check the loaded value with `sudo nginx -T \| grep -n server_name`. |
| HTTP/3 never negotiates | UDP/443 closed in the cloud firewall/security group, a self-signed certificate (HTTP/3 requires a trusted one), or a CDN terminating QUIC in front of the server. |
| Security headers vanish on asset responses | A `location` with its own `add_header` discards the inherited ones. Re-include `/etc/nginx/security_headers` in that location — exactly what the asset blocks in these templates do. |
| `502` on a reverse proxy | Upstream not listening on `{{reverse_proxy_url}}`, or it expects a different `Host`/SNI. Check `proxy_ssl_name` and the app's bind address (usually `127.0.0.1`, not `0.0.0.0`). |
| Site serves old HTML after a deploy | The static template caches `html`/`htm` for 30 days. Remove them from the asset regex, lower `expires`, or deploy hashed filenames. |
| Edited vhost keeps reverting | CloudPanel re-rendered it from its template. Apply the change in the **Vhost editor** instead of `sites-enabled/`. |

---

## 📦 Requirements

| Dependency | Purpose |
|------------|---------|
| [CloudPanel](https://www.cloudpanel.io/) v2 | Provides the Vhost editor, the `{{…}}` renderer, certificates and log viewer these templates rely on |
| nginx ≥ 1.25.1 with `--with-http_v3_module` | Required by the `listen … quic`, `http2 on` and `http3 on` lines (CloudPanel on Ubuntu 24.04 / Debian 12 ships nginx 1.26, where HTTP/3 is experimental) |
| `/etc/nginx/global_settings` + `/etc/nginx/security_headers` | Written by [`cloudpanel-fix.sh`](../linux-scripts/cloudpanel-fix.sh); the templates `include` them unconditionally |
| PHP-FPM pool | Required by the PHP and WordPress templates (`{{php_fpm_port}}`, `{{php_settings}}`) |
| UDP **and** TCP 443 open | TCP for HTTP/2, UDP for HTTP/3 |
| Trusted TLS certificate | HTTP/3 does not work with a self-signed certificate |

---

## 📝 Notes

- **Relationship to CloudPanel's templates.** CloudPanel ships its own vhost templates and publishes them nightly in [`cloudpanel-io/vhost-templates`](https://github.com/cloudpanel-io/vhost-templates); these files are maintained here as hardened variants (headers by include, asset caching, upload hardening, reverse-proxy timeouts). After a major CloudPanel upgrade, diff against the upstream template before applying, so a newly required placeholder is not dropped.
- **`{{settings}}` belongs to CloudPanel.** Keep the placeholder: CloudPanel uses it to inject site-level settings (HTTP→HTTPS redirect, per-site options). Deleting it silently removes those settings from the rendered vhost.
- **Certificate renewals are safe.** Certificates are referenced through `{{ssl_certificate}}` / `{{ssl_certificate_key}}`, so CloudPanel's renewal cron rewrites the paths it manages without touching your template logic.
- **`add_header` inheritance is per context.** Once a `location` declares any `add_header`, the `add_header` directives from `server`/`http` are no longer inherited. That is why the asset blocks re-`include /etc/nginx/security_headers`; any new location with headers needs the same treatment.
- **`Access-Control-Allow-Origin: "*"` on assets** lets fonts, CSS and JS be shared across subdomains/CDNs. Drop it if your assets are same-origin only and you prefer a tighter policy.
- **`expires 30d` means deploy-time cache busting.** Filenames must change (hashes, query strings) or clients keep the old asset for a month.
- **Regex location order matters.** nginx tests `location ~` / `~*` in the order they appear; keep asset blocks before the catch-all PHP block, as the templates do.
- **These templates do not replace Fail2Ban.** Login, probe and scanner protection is installed by [`fail2ban-setup.sh`](../linux-scripts/fail2ban-setup.sh). The 3600 s WordPress admin timeout and the reverse-proxy 900 s timeouts deliberately favour slow legitimate work, so keep the jails enabled.
- **No backup of the previous vhost is kept by these files.** The templates are plain text: keep the rendered file you replace (Option B step 1) or CloudPanel's own revision history until the new vhost is verified.

---

<!-- footer -->
---

## 🧑‍💻 Consulting and technical support

- For personal support and queries, please submit a new issue to have it addressed.
- For commercial related questions, please [**contact me**][ivancarlos] for consulting costs.

| 🩷 Project support |
| :---: |
| If you found this project helpful, consider [**buying me a coffee**][buymeacoffee] |
| Thanks for your support, it is much appreciated! |

[ivancarlos]: https://ivancarlos.me
[buymeacoffee]: https://www.buymeacoffee.com/ivancarlos

