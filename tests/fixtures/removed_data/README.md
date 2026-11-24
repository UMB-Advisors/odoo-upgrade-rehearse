Test copies of OpenUpgrade-style `removed_data.md` files in the schema the verifier reads (`sets:`,
`removed:`, optional `moved:` / `additions:`; see `tools/parity_verify.py` read_removed_data). The
rehearsal reads the real ones from the OpenUpgrade checkout (`--openupgrade`), where a migration ships
one; these only feed the unit tests.
