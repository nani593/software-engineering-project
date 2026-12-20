# Docker instructions

- Keep container-specific configuration under `docker/`.
- Prefer reproducible builds and avoid embedding credentials in images.
- Use environment variables or runtime secret injection for configuration.
- Keep generated data and local repository clones outside container images.
