"""Reviewed config writers must not grow or change input handling without review."""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.connector_config_writers import inventory

# Full enclosing-function AST hashes cover the source of cfg, not just `row.config = cfg`.
REVIEWED = {
    # The five Airtable webhook writers re-pinned by security run 5 (#1425): each returns
    # without writing when run_ctx.pin_refuses (a reused connection id). Reviewed: it only
    # REFUSES a write; what is written and from where is unchanged.
    "airtable_webhooks.py:_persist_webhook_health": (
        "0f854d978c3eff5ddd269a49638b20d5f14e2246f02a21371be4cbf473c2918f"
    ),
    "airtable_webhooks.py:_advance_airtable_cursor": (
        "eae39aef2ef02581f53342f19c3376d4e62aa068c49a816c540a1bcb96ac779b"
    ),
    "airtable_webhooks.py:_touch_webhook_ping": (
        "cae3324dc1a68ef3d7a248e4946caeb392fae7d75ef1c90e7837d49339c8b840"
    ),
    "airtable_webhooks.py:_add_pending_records": (
        "9a79a79f5bdb59953ca2326780089a2f5e14bd71b90397a8e3f8f91646a000b7"
    ),
    "airtable_webhooks.py:_remove_pending_records": (
        "1220fd749267b715008ad9fc7204c8fec98731533b9bcce145f2446848b458ac"
    ),
    # Re-pinned by the 10-07 release sweep: #579 (66d6df5fd) added self.fetch_notes and
    # #587 (97006ab4d) added self._fetch_chars to Connector.__init__. Reviewed: neither
    # touches config or secret; self.config = config or {} and its input are unchanged, so
    # credential-host confinement holds.
    "base.py:__init__": ("1da3357c41f1fc1e4b792286b7d133fed24973e600202d713fd179289a0cb64d"),
    # Added by the next/connectors full sweep (2026-10-10), Plytix 9c3a6005b. Reviewed: writes
    # only `plytix_patch_semantics` (merge_proven / replace_detected) via the reviewed
    # store.patch_config_merge; Plytix is a fixed-host kind (pim/auth.plytix.com), no host,
    # URL or secret is read or written. An admin can still set the key via `connector update
    # --config`: accepted in the plytix review as an operator decision on their own data.
    "plytix.py:_persist_semantics": (
        "04e644a8a1f394ab6843a4e9beb709de065944bef245937990eecc853e0c89d6"
    ),
    # Re-pinned by the security run 4 integration (connectors #1273): an unknown key that
    # made Jira refuse the whole search is split out and dropped from jira_pending. Reviewed:
    # writes only `jira_pending` under CONFIG_LOCK; no host, URL or secret is read or written.
    "store.py:jira_translate_pending": (
        "d12245e3b59668ac01b1fc2c98c0d3216802cf891681a466f748aaad03278059"
    ),
    # Re-pinned by the next/connectors full sweep (2026-10-10): GitHub 77060bfdc added
    # `_drop_server_owned(cfg)` to create and update (strips caller-supplied `*_branch_state`
    # keys only a run may write) and Google Docs fbaf81e45 added `_normalize_secret` (validates
    # and minifies the gdocs service account key, token_uri pinned to Google). Reviewed: both
    # only NARROW input; `_validate_config_urls`, `_refuse_unreadable_destination` and
    # `_pin_secret_to_host` still see the same merged config, so credential-host confinement
    # holds.
    "store_part2.py:create": ("c27a1c4c427360916495b0a95846b544a6321c951f7c7f14ea63a02fc0032811"),
    # update and patch_config re-pinned by the FIX-config-writers gate (2026-10-14): the
    # Connected projects locales fix 62941d459 added `can_add_languages` and a language plan
    # (`_language_plan`, decided under the lock after `_validate_config_urls`, read-only on
    # copies of old/new config; a refusal raises before commit so nothing is saved) applied
    # after the commit outside the lock (`_apply_language_plan`, whose write-back goes through
    # patch_config again, so it is validated and host-pinned like any other write).
    # Reviewed: `_refuse_unreadable_destination`, `_drop_server_owned`, `_validate_config_urls`
    # and `_pin_secret_to_host` see the same merged config in the same order, secret clearing,
    # audit, customer re-scope (MED-3) and content type are unchanged; the plan touches only
    # target_locales / target_locale / language_set_id, so credential-host confinement holds.
    # create, update and patch_config re-pinned by security run 2 (connectors group):
    # `_refuse_foreign_language_set` raises before any write when the supplied
    # language_set_id names another org's set. Reviewed: it only REFUSES input; the merged
    # config, URL validation, host pin and secret handling are unchanged, so
    # credential-host confinement holds.
    # create, update and patch_config re-pinned by the security run 5 integration (output
    # #1413): refuse_bad_config_locales raises before any write when target_locales,
    # target_locale or source_locale is not a language code (a stored legacy value left
    # unchanged passes). Reviewed: it only REFUSES input; the merged config, URL validation,
    # host pin and secret handling are unchanged.
    # Run 6 #1533: reject an identity-only Zendesk secret change before the partial merge.
    # Reviewed: no change to URL validation, destination pinning, scope or secret clearing.
    "store_part2.py:update": ("7309895934165e0f35ce69426aac9368d9e040e23bf3b769c58429c7967910fc"),
    # patch_config and patch_config_merge re-pinned by the security run 4 integration
    # (tenancy #1216 #1275): a run pinned to its connection row writes nothing to a reused
    # id (run_ctx.pin_refuses). Reviewed: it only REFUSES a write; the merged config, URL
    # validation, host pin and secret handling are unchanged.
    "store_part2.py:patch_config": (
        "a3e6d688db62722a12529587d96de61b20f1ce2fb85ceeb38dd1937582646ae2"
    ),
    # Re-pinned by #666 (fix/666-stale-hash): `hashes_remove` / `remove_casefold` pop keys
    # from the named hash map before the delta merge. Reviewed: only entries of the given
    # hashes_key are removed; no host, URL or secret is read or written, and the merged
    # config still passes _validate_config_urls.
    "store_part2.py:patch_config_merge": (
        "a021513f81356417d28c9598d939e52f5b7a44a607add65db10de6b3bd5a526d"
    ),
    # Re-pinned by security run 5 (tenancy #1434): like patch_config, a pinned run writes
    # nothing to a reused id (run_ctx.pin_refuses). Reviewed: it only REFUSES a write.
    "store_part2.py:patch_config_nested": (
        "dd3e3778035c43bcf9aeb2d7e995892d3f0ff18fa29c2a1fdd81eb4b3c9eb699"
    ),
    # Re-pinned by security run 3 (#1108): only well-formed, bounded issue keys are stored
    # and a full list refuses new keys instead of evicting old ones. Reviewed: writes only
    # `jira_pending`; no host, URL or secret is read or written.
    # Re-pinned by the security run 4 integration (connectors #1273): it also counts the
    # refused keys in `jira_pending_dropped`, and jira_clear_pending (admin action) empties
    # `jira_pending` and that count. Reviewed: only those two keys are written; no host, URL
    # or secret is read or written.
    "store_part2.py:jira_record_pending": (
        "e51a3c26f562c20132e0c873f71a44e8636225f9825c51d70d431e70c7f3395f"
    ),
    "store_part2.py:jira_clear_pending": (
        "71988e539511915e936ab0df1759f8caadcf1003412405276ced087f291ebeab"
    ),
    # Re-pinned by the shop-1010 gate: #659 (53e5da5c2) added `source_language` as a
    # fallback for the source locale kept by the prune. Reviewed: it only widens which
    # locale keys survive; no host, URL or secret is read or written.
    "store_part2.py:prune_orphaned_config": (
        "a950a8622cec324add5b0a8f81418a8276c0ed2ea28eab77290f90331b4db45a"
    ),
    "wordpress.py:persist_mode": (
        "264e91ebda7bca8456764cf054b67e492882811aca9064bce53b4e76f44690aa"
    ),
    "wordpress.py:_persist_written": (
        "cf9f15981b9452ba3691fb78d8dee4e381486104ab3a58031a86fd7376883ed3"
    ),
}


def main():
    assert "verify_connector_config_writers" in (ROOT / "scripts/pregate.py").read_text(
        encoding="utf-8"
    ), "Pregate must fail if this suite is absent"
    expected = {key: [digest] for key, digest in REVIEWED.items()}
    assert inventory(ROOT) == expected, "Config writer changed: review credential-host confinement"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory = root / "app/services/connectors"
        directory.mkdir(parents=True)
        assert inventory(root) != expected, "Missing writers must fail"
        (directory / "new.py").write_bytes(b"def new(row, data):\n    row.config = data\n")
        assert "new.py:new" in inventory(root), "New writers must be found"
        for statement in (
            "row.config['host'] = data",
            "row.config.update(data)",
            "query.values(config=data)",
            "setattr(row, 'config', data)",
        ):
            (directory / "new.py").write_bytes(f"def new(row, data):\n    {statement}\n".encode())
            assert "new.py:new" in inventory(root), statement
    print("CONNECTOR CONFIG WRITERS OK")


if __name__ == "__main__":
    main()
