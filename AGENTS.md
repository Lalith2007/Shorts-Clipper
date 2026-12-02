# Shorts-Clipper source maintenance

- Keep attribution to [mutonby/OpenShorts](https://github.com/mutonby/openshorts) and the original license. See [architecture and tests](docs/architecture.md) for module locations and verification.

- Use plain text for code comments, logs, test messages, and UI labels. Use existing accessible icon components for decorative UI icons, not emoji glyphs. Preserve user-provided text and stored data.
- On dependency changes and before releases, scan imports and direct dependencies. Check CLI, lazy imports, build config, and peer dependencies before removing anything. Update lockfiles and run the affected checks.
- Keep maintenance out of running job environments. Verify in isolation before deploying; do not uninstall packages from a shared environment or restart an active worker for cleanup.
