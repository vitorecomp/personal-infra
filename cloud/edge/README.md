# Edge (`cloud/edge`)

Shared Caddy for the GCP VM: terminates TLS for `$BLOG_DOMAIN` (proxied to the Ghost container over
the `edge` docker network, alias `blog-ghost`). It is the only container publishing ports (80/443).

- `BLOG_DOMAIN` and `ACME_EMAIL` are synced from GitHub Secrets into `/opt/stacks/edge/.env` by
  `deploy-blog.yml` (`--sync-env BLOG_DOMAIN,ACME_EMAIL`).
- The TLS mode lives in `/opt/stacks/edge/.env` (`BLOG_TLS`): the ACME email for Let's Encrypt, or
  `internal` while the hostname's DNS does not point at the VM yet.
- Certificates persist in the `edge_caddy-data` volume.
- Deploy: `python3 cloud/scripts/deploy_stack.py --stack edge --host deploy@<vm>` (`deploy-blog.yml`
  runs it before deploying the blog).
