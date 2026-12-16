# Contributing

1. Fork the repository and create a feature branch from `main`.
2. Keep code, comments, README and configuration examples in English.
3. Never commit personal configuration or secrets (`config.toml`, `secrets.json`,
   `state.db`, caches, logs, `rename_logs/`, `mapping_overrides.json`).
4. Run before opening a pull request:

   ```bash
   python -m compileall -q bitvault gui.py transcode.py
   python -m unittest discover -s tests -v
   ```

5. Describe user-visible changes in `CHANGELOG.md` under "Unreleased".
