# Instructions for contributors and agents

## Documentation

- User documentation lives only in the books, as `session_docs` pages (language `en`, one slug per page, front matter with `title` and `description` as JSON-quoted strings). The pages are served at `https://abt.nz/it-support/en/docs/<slug>/`. There are no user documentation files in this repository (`docs/ci.md` and `PROTOCOL.md` are developer documents).
- A change a user can see (a new or changed MCP tool, setting, endpoint, install or consent behaviour, limit) updates those pages with `session_docs` in the same piece of work. It may be written before the merge; if the merge does not happen, undo it with `session_docs revert`.
- Something that is removed is removed from the pages too.
- A settings change regenerates the configuration page with `python tools/gen_configuration_md.py` and writes its output with `session_docs` to the page `configuration`.
- Write in English. Keep internal infrastructure, ledger ids and secrets out of the pages, and out of this repository: it is public.
