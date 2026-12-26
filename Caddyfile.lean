# Automatic HTTPS (Let's Encrypt) for Growth OS alone.
# Point the GROWTH_DOMAIN A record at this server before starting Caddy: the HTTP-01
# challenge needs the name to resolve here, or certificate issuance fails and retries.
# The n8n site block is absent on purpose. See docker-compose.lean.yml.
{$GROWTH_DOMAIN} {
	header {
		# The app sets the security headers itself (main.SECURITY_HEADERS); this only stops the
		# proxy advertising what it is.
		-Server
	}
	reverse_proxy growth-api:8080
}
