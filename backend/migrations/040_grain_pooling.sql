-- 040: grade pooling across stores, per-store issue/return ledger, issue replay.
--
-- A refill round (补填单) is always issued within ONE particle grade, but the
-- dose may be assembled from several stores (仓) of that grade, ordered by
-- store code.  Every issue/return is therefore recorded per store; the
-- round-level granule_movements primary key becomes (round_ref, kind,
-- store_code) so "各仓发退" can be reconciled from the ledger.

ALTER TABLE granule_movements
    ADD COLUMN IF NOT EXISTS store_code text REFERENCES grain_stores(code),
    ADD COLUMN IF NOT EXISTS bag_no text;

-- Legacy rows (one summary row per round/kind) belonged to the round's
-- surveyed anchor store; attribute them there before tightening the key.
UPDATE granule_movements AS m
SET store_code = r.store_code
FROM fill_rounds AS r
WHERE m.round_ref = r.ref AND m.store_code IS NULL;

ALTER TABLE granule_movements DROP CONSTRAINT IF EXISTS granule_movements_pkey;
ALTER TABLE granule_movements
    ADD CONSTRAINT granule_movements_round_kind_store_key
    PRIMARY KEY (round_ref, kind, store_code);

CREATE INDEX IF NOT EXISTS granule_movements_round_kind_idx
    ON granule_movements (round_ref, kind);

-- One issuing decision per refill round.  The row freezes the grade selected
-- by the "smallest estimate among grades that can be fully assembled" rule
-- and the estimate grams that were assembled.  Repeating the same issue call
-- replays this row instead of deducting stock again.
CREATE TABLE IF NOT EXISTS round_issue_orders (
    round_ref text PRIMARY KEY REFERENCES fill_rounds(ref),
    idempotency_key text UNIQUE,
    selected_grade text NOT NULL CHECK (selected_grade IN ('fine','medium','coarse')),
    estimate_g int NOT NULL CHECK (estimate_g > 0),
    required_g int NOT NULL CHECK (required_g > 0),
    total_issued_g int NOT NULL CHECK (total_issued_g > 0),
    requested_quantity_g int CHECK (requested_quantity_g IS NULL OR requested_quantity_g > 0),
    actor text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);
