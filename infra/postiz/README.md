# Self-hosted Postiz

Full Postiz (scheduler, calendar, all providers) on its own host, `vyomquant-postiz`
(EC2 `t3a.medium`, ap-south-1, Elastic IP 13.205.122.211), served at https://postiz.vyomquant.in.

* **Access:** SSM only (no SSH). Security group `vyomquant-postiz-sg` opens 80/443.
* **Install / re-apply:** copy this folder to `/opt/postiz` and run `./setup.sh postiz.vyomquant.in`.
  It generates `.env` (database passwords, JWT secret) once, on the host, and never prints it.
* **Platform keys:** put each as a SecureString in SSM Parameter Store under
  `/vyomquant/postiz/<ENV_NAME>` (for example `/vyomquant/postiz/LINKEDIN_CLIENT_ID`), then run
  `./setup.sh` again; `load-keys.sh` writes them to `keys.env` (mode 600). The host role
  `vyomquant-postiz-ec2` can read only that path.
* **OAuth redirect URLs** to register in each platform's developer app:
  `https://postiz.vyomquant.in/integrations/social/<provider>` (for example `.../linkedin`,
  `.../x`, `.../youtube`, `.../instagram`, `.../tiktok`).
* **Registration:** open until the owner account exists, then set `DISABLE_REGISTRATION=true`
  in `.env` and re-run `setup.sh`.
* **Growth OS link:** create an API key in Postiz (Settings -> Public API) and paste it with the
  Postiz URL in Growth OS -> 1 . Setup -> Postiz to import channels.
