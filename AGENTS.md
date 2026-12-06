# MediaBot

MediaBot is a Russian-language Telegram bot for a home media server. The Python package is `mediabot/`. The Git checkout contains the build context, while the Docker deployment can keep Compose files, environment variables, and SQLite data in a separate runtime directory.

- Use `python -m unittest discover -s tests -q` for regression tests. `tests/test_mediabot.py` exercises search, context, and confirmation; `tests/test_core.py` covers the service clients and persistence. The voice tests use FFmpeg and a local protocol stub.
- Route explicit media commands before title search or free-form AI. Resolve series against Sonarr and preserve the selected series across follow-ups. For progress on season downloads, use Sonarr file counts for ordinary seasons.
- Keep downloads and changes to monitoring behind the Telegram confirmation flow. Mock those writes in tests. Use read-only catalog or release previews for live checks.
- Keep the working `.env` and SQLite data on the deployment host. MediaBot reads media data through service APIs. Use `.env.example` for published examples. The README documents installation and the separate-runtime layout.
