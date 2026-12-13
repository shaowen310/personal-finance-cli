"""link_transfers.py — link inter-bank and intra-bank transfers.

After consolidating IRs from multiple banks, these passes scan for transaction
pairs where money moved between accounts:

  * **Inter-bank**: accounts at *different* institutions (e.g.
    DBS FAST OUT $1,000 → OCBC FAST IN $1,000).
  * **Intra-bank**: current accounts at the *same* institution (e.g.
    DBS Savings → DBS Current $500).
  * **Currency Conversion**: multi-currency internal transfers within the same
    bank (e.g. UOB "Currency Conversion" SGD↔JPY, UOB "Funds Transfer
    mBK-<own account>" SGD↔JPY, or ICBC same-description cross-currency legs).
    Matched by a shared reference/description signal rather than equal amounts.
  * **CC Payment**: credit card payments from a current account to a credit
    card at the *same* institution (e.g. Current Account → Credit Card $500).
    Matched by absolute amount (not sum, since both sides can be negative).
  * **Investment Transfer**: a transfer from an asset account into one of the
    user's own investment accounts (SRS / Unit Trust / Fixed Deposit). Matched
    by (posted_date + equal magnitude + the asset leg referencing the investment
    account number). Unlike every other internal transfer, it is allowed as a
    *single* leg — the investment account may not record its principal in the
    consolidated IR, so requiring a twin would wrongly leave the source debit as
    an expense.

These are internal transfers that should be flagged to avoid double-counting in
net-worth calculations.

Linking rules (all must hold):
  1. Posted dates within a +/-3 day settlement window (inter-bank transfers such
     as FAST commonly post on the next business day, and across a weekend that can
     be 2-3 days later, so an exact same-day match is too strict).
  2. Opposite amounts: ``abs(A.amount + B.amount) < 1e-2``
     (not required for currency conversions — amounts differ by exchange rate)
  3. Neither transaction already flagged ``is_internal_transfer``
     (avoids interfering with FD↔CA linking handled by ``link_fd_to_ca``)
  4. Inter-bank: different institutions; intra-bank: same institution, different
     current accounts.
  5. Currency conversion: same institution, different currency, opposite cash
     direction, and one of these shared signals: "Currency Conversion" with a
     common reference ID, identical descriptions at ICBC, or UOB
     "Funds Transfer mBK-<destination account>" paired with a credit that names
     the source currency and amount.

When a pair is matched:
  * ``is_internal_transfer = True`` on BOTH transactions
  * ``linked_txn_ids`` cross-linked bidirectionally
  * ``link_labels`` appended with ``"inter_bank"``, ``"intra_bank"``,
    ``"currency_conversion"``, or ``"cc_payment"`` (deduped)
  * A warning emitted to ``statement.warnings``

Runs after ``consolidate_statements()`` and before ``verify_txn_links()``.
Idempotent: already-matched transactions are skipped.

Naming convention
-----------------
This module's passes use the ``link_*`` verb from the contract documented in
``pfa_ir_verifier.verify`` (module docstring): ``link_*`` denotes a *mutating*
relationship pass that writes ``is_internal_transfer`` / ``linked_txn_ids`` /
``link_labels`` (and, for single-leg investment transfers, synthesises a write-off
transaction). Read-only / warning-only checks use ``detect_*`` / ``verify_*`` instead.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import cast

# JSONValue lives in the schema submodule but is not re-exported by the
# package __init__; import it directly for the extras casts below.
from pfa_ir_schema import Account, ParsedStatement, Transaction, generate_txn_id
from pfa_ir_schema.ir_schema import JSONValue
from pfa_ir_schema.relations import (
    REL_CC_PAYMENT,
    REL_CURRENCY_CONVERSION,
    REL_INTER_BANK,
    REL_INTRA_BANK,
    REL_INVESTMENT_TRANSFER,
)

# Keywords that mark a transaction as a genuine transfer (as opposed to an
# ordinary spend/income that merely happens to be opposite another transaction
# on the same day). Used to avoid false "internal transfer" links between
# unrelated same-day/opposite-amount transactions (e.g. a LAUNDRY charge
# paired with an unrelated credit).
_TRANSFER_KEYWORD_RE = re.compile(
    r"\b(TRANSFER|FAST|PAYNOW|PAYNOW|IBG|GIRO|TT|TELEGRAPHIC|INTERBANK|"
    r"INTER-BANK|INWARD|OUTWARD|WIRE|REMITTANCE|TRF)\b",
    re.IGNORECASE,
)


def _is_transfer_like(description: str) -> bool:
    """Return True if the description looks like a transfer between accounts."""
    return bool(_TRANSFER_KEYWORD_RE.search(description or ""))


# Tokens that mark the current-account side of a genuine credit-card payment.
# A real CC payment posts on the current account with a description such as
# "PAYMENT", "PAYMENT THANK YOU", or "CC PAYMENT". Requiring this token on the
# current-account side prevents unrelated same-day, equal-magnitude lines (e.g.
# an INTEREST CREDIT on the savings account paired with a CCY CONVERSION FEE on
# the card) from being wrongly linked as an internal "cc_payment" transfer.
_CC_PAYMENT_TOKEN_RE = re.compile(
    r"(payment thank you|cc payment|payment)",
    re.IGNORECASE,
)


def _looks_like_cc_payment(description: str) -> bool:
    """Return True if the current-account description looks like a CC payment."""
    return bool(_CC_PAYMENT_TOKEN_RE.search(description or ""))


def _parse_posted_date(posted_date: str | None) -> "date | None":
    """Parse a ``YYYY-MM-DD`` posted_date into a ``datetime.date``.

    Returns ``None`` for missing or malformed values so callers can skip them.
    """
    if not posted_date:
        return None
    try:
        return datetime.strptime(posted_date, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _record_detection_stat(statement: ParsedStatement, key: str, value: JSONValue) -> None:
    """Record a detection counter under ``extras["consolidation"]["transfers"][key]``.

    ``extras`` values are ``JSONValue`` (may be list/num/None), so the nested
    dicts are narrowed with ``cast`` before use; every level is copied first so
    the original dict tree is never mutated in place.
    """
    extras = dict(statement.extras or {})
    cons = dict(cast("dict[str, JSONValue]", extras.get("consolidation", {}) or {}))
    transfers_extras = dict(cast("dict[str, JSONValue]", cons.get("transfers", {}) or {}))
    transfers_extras[key] = value
    cons["transfers"] = transfers_extras
    extras["consolidation"] = cons
    statement.extras = extras


# Account types treated as the user's own investment accounts. A transfer from
# an asset account into one of these is an internal transfer (money moved between
# the holder's own accounts), not new spending.
_INVESTMENT_ACCOUNT_TYPES = frozenset({"srs", "unit_trust", "fixed_deposit"})

# Two-letter account-type abbreviations used in human-facing warnings, mirroring
# the "CA"/"CC" style of the CC-payment warning (CA = current, CC = credit card).
_ACCOUNT_TYPE_ABBR = {
    "current": "CA",
    "credit_card": "CC",
    "savings": "SA",
    "ewallet": "EW",
    "unit_trust": "UT",
    "srs": "SR",
    "fixed_deposit": "FD",
}


def _acct_type_abbr(account_type: str) -> str:
    """Abbreviate an account type for warnings, e.g. 'current' -> 'CA'."""
    key = (account_type or "").lower()
    return _ACCOUNT_TYPE_ABBR.get(key, (key or "?").upper()[:2])


def link_inter_bank_transfers(statement: ParsedStatement) -> ParsedStatement:
    """Link inter-bank internal-transfer transaction pairs.

    Mutates and returns *statement*. Idempotent (skips already-linked txns).

    Parameters
    ----------
    statement : ParsedStatement
        The consolidated statement (post merge, pre verify_txn_links).

    Returns
    -------
    ParsedStatement
        The same statement, mutated in place with links and warnings added.
    """
    # Build (account_no → institution) lookup from Account.institution.
    institution_by_account: dict[str, str] = {}
    for acct in statement.accounts:
        inst = (acct.institution or "").strip()
        if inst:
            institution_by_account[acct.account_no] = inst

    # Flatten candidate transactions with their parsed posted_date so we can match
    # across a settlement window. Inter-bank transfers (e.g. FAST) often post on the
    # next business day, and across a weekend that can be 2-3 days later, so an
    # exact same-day match would miss them. We therefore allow a +/-3 day window.
    candidates: list[tuple[int, Account, Transaction, date]] = []
    for ai, acct in enumerate(statement.accounts):
        for txn in acct.transactions or []:
            # Skip already-internal-transfer txns (preserve FD↔CA links).
            if not txn.posted_date or txn.is_internal_transfer:
                continue
            dt = _parse_posted_date(txn.posted_date)
            if dt is None:
                continue
            candidates.append((ai, acct, txn, dt))

    matched_pairs = 0
    used: set[int] = set()
    n = len(candidates)
    for i in range(n):
        if i in used:
            continue
        _, acct_a, txn_a, dt_a = candidates[i]
        inst_a = institution_by_account.get(acct_a.account_no, "")
        if not inst_a:
            continue

        for j in range(i + 1, n):
            if j in used:
                continue
            _, acct_b, txn_b, dt_b = candidates[j]
            inst_b = institution_by_account.get(acct_b.account_no, "")

            # Must be different institutions.
            if not inst_b or inst_a == inst_b:
                continue

            # Allow a +/-3 day settlement window (weekends / holidays).
            if abs((dt_a - dt_b).days) > 3:
                continue

            # Must be opposite amounts (within tolerance).
            if abs(txn_a.amount + txn_b.amount) > 1e-2:
                continue

            # Both sides must look like transfers. A bare merchant charge
            # (e.g. "LAUNDRY") paired with an unrelated same-day credit is
            # not an internal transfer.
            if not _is_transfer_like(txn_a.description) or not _is_transfer_like(txn_b.description):
                continue

            # Match found — cross-link.
            used.add(i)
            used.add(j)

            _cross_link(txn_a, txn_b)
            matched_pairs += 1

            # Emit warning.
            warn = (
                f"Inter-bank transfer detected: {txn_a.txn_id!r} "
                f"({_acct_type_abbr(acct_a.account_type)} {acct_a.account_no}, {inst_a}) → "
                f"{txn_b.txn_id!r} "
                f"({_acct_type_abbr(acct_b.account_type)} {acct_b.account_no}, {inst_b}), "
                f"amount {abs(txn_a.amount):,.2f}, dates {txn_a.posted_date} / {txn_b.posted_date}"
            )
            if warn not in statement.warnings:
                statement.warnings.append(warn)
            break  # One match per txn_a; move to next txn_a.

    # Record detection stats in extras.
    _record_detection_stat(statement, "inter_bank_detected", matched_pairs)

    return statement


def _cross_link(
    txn_a: Transaction,
    txn_b: Transaction,
    labels: tuple[str, ...] = (REL_INTER_BANK,),
    mark_internal: bool = True,
) -> None:
    """Cross-link *txn_a* and *txn_b* and append *labels* to both.

    When *mark_internal* is True (default), both transactions are flagged
    ``is_internal_transfer``. Currency conversions should pass False: an FX
    conversion is a balance re-denomination within one multi-currency account,
    not a transfer *between* the user's own accounts, so it must not be treated
    as an internal transfer (doing so creates phantom inflows/outflows that
    never balance).
    """
    if mark_internal:
        txn_a.is_internal_transfer = True
        txn_b.is_internal_transfer = True

    if txn_b.txn_id not in txn_a.linked_txn_ids:
        txn_a.linked_txn_ids = list(txn_a.linked_txn_ids) + [txn_b.txn_id]
    if txn_a.txn_id not in txn_b.linked_txn_ids:
        txn_b.linked_txn_ids = list(txn_b.linked_txn_ids) + [txn_a.txn_id]

    for lbl in labels:
        if lbl not in txn_a.link_labels:
            txn_a.link_labels = list(txn_a.link_labels) + [lbl]
        if lbl not in txn_b.link_labels:
            txn_b.link_labels = list(txn_b.link_labels) + [lbl]


def link_intra_bank_transfers(statement: ParsedStatement) -> ParsedStatement:
    """Link intra-bank current-account transfer transaction pairs.

    In a consolidated statement, a transfer between two current accounts at
    the **same** bank (e.g. DBS Savings → DBS Current) appears twice — once
    as a debit and once as a credit on the same day. This pass identifies
    those matched pairs, marks both as ``is_internal_transfer``, cross-links
    ``linked_txn_ids``, and labels them ``"intra_bank"``.

    Linking rules (all must hold):
      1. Same institution (intra-bank)
      2. Different current accounts (``account_type == "current"``)
      3. Same ``posted_date``
      4. Opposite amounts: ``abs(A.amount + B.amount) < 1e-2``
      5. Neither transaction already flagged ``is_internal_transfer``

    Mutates and returns *statement*. Idempotent (skips already-linked txns).

    Parameters
    ----------
    statement : ParsedStatement
        The consolidated statement (post merge, pre verify_txn_links).

    Returns
    -------
    ParsedStatement
        The same statement, mutated in place with links and warnings added.
    """
    # Build (account_no → institution) lookup from Account.institution.
    institution_by_account: dict[str, str] = {}
    for acct in statement.accounts:
        inst = (acct.institution or "").strip()
        if inst:
            institution_by_account[acct.account_no] = inst

    # Flatten candidate transactions (current accounts only) with parsed dates so
    # we can match across a settlement window. Same-institution transfers can also
    # post a few days apart over a weekend, hence the +/-3 day tolerance.
    candidates: list[tuple[int, Account, Transaction, date]] = []
    for ai, acct in enumerate(statement.accounts):
        if acct.account_type != "current":
            continue
        for txn in acct.transactions or []:
            if not txn.posted_date or txn.is_internal_transfer:
                continue
            dt = _parse_posted_date(txn.posted_date)
            if dt is None:
                continue
            candidates.append((ai, acct, txn, dt))

    matched_pairs = 0
    used: set[int] = set()
    n = len(candidates)
    for i in range(n):
        if i in used:
            continue
        _, acct_a, txn_a, dt_a = candidates[i]
        inst_a = institution_by_account.get(acct_a.account_no, "")
        if not inst_a:
            continue

        for j in range(i + 1, n):
            if j in used:
                continue
            _, acct_b, txn_b, dt_b = candidates[j]
            inst_b = institution_by_account.get(acct_b.account_no, "")

            # Must be the SAME institution (intra-bank).
            if not inst_b or inst_a != inst_b:
                continue
            # Must be DIFFERENT accounts.
            if acct_a.account_no == acct_b.account_no:
                continue
            # Allow a +/-3 day settlement window (weekends / holidays).
            if abs((dt_a - dt_b).days) > 3:
                continue
            # Must be opposite amounts (within tolerance).
            if abs(txn_a.amount + txn_b.amount) > 1e-2:
                continue

            # Both sides must look like transfers (same rationale as the
            # inter-bank pass: avoid linking unrelated same-day charges).
            if not _is_transfer_like(txn_a.description) or not _is_transfer_like(txn_b.description):
                continue

            # Match found — cross-link.
            used.add(i)
            used.add(j)

            _cross_link(txn_a, txn_b, labels=(REL_INTRA_BANK,))
            matched_pairs += 1

            warn = (
                f"Intra-bank transfer detected: {txn_a.txn_id!r} "
                f"({_acct_type_abbr(acct_a.account_type)} {acct_a.account_no}, {inst_a}) → "
                f"{txn_b.txn_id!r} "
                f"({_acct_type_abbr(acct_b.account_type)} {acct_b.account_no}, {inst_b}), "
                f"amount {abs(txn_a.amount):,.2f}, dates {txn_a.posted_date} / {txn_b.posted_date}"
            )
            if warn not in statement.warnings:
                statement.warnings.append(warn)
            break  # One match per txn_a; move to next txn_a.

    # Record detection stats in extras.
    _record_detection_stat(statement, "intra_bank_detected", matched_pairs)

    return statement


# ---------------------------------------------------------------------------
# Currency Conversion matching helpers
# ---------------------------------------------------------------------------

_CC_DESC_RE = re.compile(r"\bCurrency\s+Conversion\b", re.IGNORECASE)
_CC_ID_RE = re.compile(r"\b(\d{14,20})\b")
# UOB in-house FX: source leg "Funds Transfer mBK-<destination account>",
# destination leg "Funds Transfer <SOURCE_CCY> <source amount>".
_MBK_FX_DEBIT_RE = re.compile(
    r"\bFunds\s+Transfer\s+mBK-(\d[\d\s-]*)\b", re.IGNORECASE
)
_MBK_FX_CREDIT_RE = re.compile(
    r"\bFunds\s+Transfer\s+([A-Z]{3})\s+([\d,]+(?:\.\d{1,2})?)\b", re.IGNORECASE
)


def _extract_cc_ref_id(description: str) -> str | None:
    """Extract the trailing numeric reference ID from a Currency Conversion
    description.

    UOB's descriptions look like::

        "Currency Conversion SGD/JPY@124.69 2606120664556908"
        "Currency Conversion SGD 200.00 SGD/JPY@124.69 2606120664556908"

    Returns the rightmost 14–20 digit substring, or ``None``.
    """
    if not description:
        return None
    # Walk all matches and pick the rightmost one.
    match: re.Match[str] | None = None
    for m in _CC_ID_RE.finditer(description):
        match = m
    return match.group(0) if match else None


def link_currency_conversions(statement: ParsedStatement) -> ParsedStatement:
    """Link in-house currency-conversion transaction pairs.

    When a multi-currency account at a bank performs a currency exchange (e.g.
    UOB One Account SGD → FX+ JPY), the statement prints one row per currency
    leg.  The SGD leg is a debit and the foreign-currency leg is a credit; they
    carry different numeric amounts because of the exchange rate, so ordinary
    intra-bank matching (``abs(A.amount + B.amount) < 1e-2``) will never pair
    them.

    Instead we group by description pattern: both legs contain ``"Currency
    Conversion"`` and end with the same numeric reference ID (e.g.
    ``2606120664556908``).

    Linking rules (all must hold):
      1. Both descriptions match ``Currency Conversion`` (case-insensitive).
      2. Both share the same numeric reference ID extracted from the
         description.
      3. Both are from the **same** institution.
      4. Neither is already flagged ``is_internal_transfer``.

    Mutates and returns *statement*. Idempotent (skips already-linked txns).

    Parameters
    ----------
    statement : ParsedStatement
        The consolidated statement (post merge, pre verify_txn_links).

    Returns
    -------
    ParsedStatement
        The same statement, mutated in place with links and warnings added.
    """
    # Build (account_no → institution) lookup.
    institution_by_account: dict[str, str] = {}
    for acct in statement.accounts:
        inst = (acct.institution or "").strip()
        if inst:
            institution_by_account[acct.account_no] = inst

    # Index candidate transactions by (institution, ref_id).
    by_key: dict[tuple[str, str], list[tuple[int, Account, Transaction]]] = {}
    for ai, acct in enumerate(statement.accounts):
        for _, txn in enumerate(acct.transactions or []):
            if txn.is_internal_transfer:
                continue
            desc = txn.description or ""
            if not _CC_DESC_RE.search(desc):
                continue
            ref_id = _extract_cc_ref_id(desc)
            if not ref_id:
                continue
            inst = institution_by_account.get(acct.account_no, "")
            if not inst:
                continue
            by_key.setdefault((inst, ref_id), []).append((ai, acct, txn))

    matched_pairs = 0
    for (inst, ref_id), entries in by_key.items():
        n = len(entries)
        if n != 2:
            # Only match *exactly* two transactions sharing the same reference.
            # If there are more (shouldn't happen in practice), skip to avoid
            # ambiguous pairing.
            continue

        _ai_a, acct_a, txn_a = entries[0]
        _ai_b, acct_b, txn_b = entries[1]

        # Must be different accounts (same account → likely a data error).
        if acct_a.account_no == acct_b.account_no:
            continue

        # Currency conversions are NOT internal transfers between own accounts
        # (they re-denominate one multi-currency account); cross-link them for
        # traceability but do not mark them as internal transfers.
        _cross_link(txn_a, txn_b, labels=(REL_CURRENCY_CONVERSION,), mark_internal=False)
        matched_pairs += 1

        warn = (
            f"Currency conversion transfer detected: {txn_a.txn_id!r} "
            f"({_acct_type_abbr(acct_a.account_type)} {acct_a.account_no}, {txn_a.currency} {txn_a.amount:,.2f}, {inst}) → "
            f"{txn_b.txn_id!r} "
            f"({_acct_type_abbr(acct_b.account_type)} {acct_b.account_no}, {txn_b.currency} {txn_b.amount:,.2f}, {inst}), "
            f"ref_id {ref_id}"
        )
        if warn not in statement.warnings:
            statement.warnings.append(warn)

    # --- Path 2: same-bank FX with no "Currency Conversion" keyword / ref id ---
    # Some banks (e.g. ICBC) print an in-house currency conversion as two legs
    # that share an *identical* description (e.g. "TRFXXXX XXXX") but differ
    # in currency, posted on the same day at the same institution, with opposite
    # cash-flow direction (one debit, one credit).  The equal description across
    # currencies is the distinguishing signal — a genuine same-bank transfer to a
    # person is normally a single currency (or carries its own transfer keyword),
    # so cross-currency same-description pairs are treated as FX conversions.
    # This heuristic is ONLY applied to ICBC_SG (see the guard below) to avoid
    # false positives at other banks.
    by_desc: dict[tuple[str, str, str], list[tuple[int, Account, Transaction]]] = {}
    for ai, acct in enumerate(statement.accounts):
        for _, txn in enumerate(acct.transactions or []):
            if txn.is_internal_transfer:
                continue
            # Skip legs already linked as a currency conversion by Path 1.
            if REL_CURRENCY_CONVERSION in (txn.link_labels or []):
                continue
            desc = (txn.description or "").strip().upper()
            if not desc or not txn.posted_date:
                continue
            inst = institution_by_account.get(acct.account_no, "")
            # Path 2 (same-description, cross-currency FX) is only safe for banks
            # that print conversions without a "Currency Conversion" keyword or
            # reference id. Currently only ICBC is known to do this, so we
            # restrict it to ICBC_SG to avoid false positives at other banks.
            if inst != "ICBC_SG":
                continue
            by_desc.setdefault((inst, txn.posted_date, desc), []).append((ai, acct, txn))

    for (inst, _posted_date, _desc), entries in by_desc.items():
        # Greedily pair one credit (inflow) with one debit (outflow) whose
        # currency differs — that difference is what marks it as an FX conversion
        # rather than a same-currency transfer.
        credits = [e for e in entries if e[2].amount > 0]
        debits = [e for e in entries if e[2].amount < 0]
        used_c: set[int] = set()
        used_d: set[int] = set()
        for ci, ce in enumerate(credits):
            if ci in used_c:
                continue
            for di, de in enumerate(debits):
                if di in used_d or ce[2].currency == de[2].currency:
                    continue
                _cross_link(ce[2], de[2], labels=(REL_CURRENCY_CONVERSION,), mark_internal=False)
                matched_pairs += 1
                used_c.add(ci)
                used_d.add(di)
                warn = (
                    f"Currency conversion transfer detected: {ce[2].txn_id!r} "
                    f"({_acct_type_abbr(ce[1].account_type)} {ce[1].account_no}, "
                    f"{ce[2].currency} {ce[2].amount:,.2f}, {inst}) → "
                    f"{de[2].txn_id!r} "
                    f"({_acct_type_abbr(de[1].account_type)} {de[1].account_no}, "
                    f"{de[2].currency} {de[2].amount:,.2f}, {inst}), "
                    f"same-description FX (desc={_desc!r})"
                )
                if warn not in statement.warnings:
                    statement.warnings.append(warn)
                break

    # --- Path 3: UOB "Funds Transfer mBK-<own account>" FX pairs ---
    # UOB prints an in-house FX conversion as two same-day legs at the same bank:
    #   * source (debit) leg:  "Funds Transfer mBK-<destination account>"
    #   * destination (credit): "Funds Transfer <SOURCE_CCY> <source amount>"
    # The destination account number on the debit and the source amount/currency
    # on the credit identify the pair unambiguously even though the amounts
    # differ by the exchange rate.
    account_by_key: dict[tuple[str, str], Account] = {}
    for acct in statement.accounts:
        inst = institution_by_account.get(acct.account_no, "")
        digits = re.sub(r"\D", "", acct.account_no or "")
        if inst and digits:
            account_by_key[(inst, digits)] = acct

    debit_candidates: dict[tuple[str, str, str], list[tuple[Account, Transaction]]] = {}
    for acct in statement.accounts:
        inst = institution_by_account.get(acct.account_no, "")
        if not inst:
            continue
        for txn in acct.transactions or []:
            if txn.is_internal_transfer or txn.amount >= 0 or not txn.posted_date:
                continue
            if REL_CURRENCY_CONVERSION in (txn.link_labels or []):
                continue
            m = _MBK_FX_DEBIT_RE.search(txn.description or "")
            if not m:
                continue
            dest_digits = re.sub(r"\D", "", m.group(1))
            dest_acct = account_by_key.get((inst, dest_digits))
            if dest_acct is None or dest_acct.account_no == acct.account_no:
                continue
            debit_candidates.setdefault((inst, txn.posted_date, dest_digits), []).append(
                (acct, txn)
            )

    for (inst, posted_date, dest_digits), entries in debit_candidates.items():
        dest_acct = account_by_key[(inst, dest_digits)]
        for src_acct, src_txn in entries:
            src_amount = abs(Decimal(str(src_txn.amount)))
            for dst_txn in dest_acct.transactions or []:
                if dst_txn.is_internal_transfer or dst_txn.amount <= 0:
                    continue
                if dst_txn.posted_date != posted_date:
                    continue
                if REL_CURRENCY_CONVERSION in (dst_txn.link_labels or []):
                    continue
                if not dst_txn.currency or src_txn.currency == dst_txn.currency:
                    continue
                m = _MBK_FX_CREDIT_RE.search(dst_txn.description or "")
                if not m:
                    continue
                if m.group(1).upper() != (src_txn.currency or "").upper():
                    continue
                try:
                    stated_amount = Decimal(m.group(2).replace(",", ""))
                except InvalidOperation:
                    continue
                if abs(stated_amount - src_amount) > Decimal("0.01"):
                    continue

                _cross_link(
                    src_txn, dst_txn, labels=(REL_CURRENCY_CONVERSION,), mark_internal=False
                )
                matched_pairs += 1
                warn = (
                    f"Currency conversion transfer detected: {src_txn.txn_id!r} "
                    f"({_acct_type_abbr(src_acct.account_type)} {src_acct.account_no}, "
                    f"{src_txn.currency} {src_txn.amount:,.2f}, {inst}) → "
                    f"{dst_txn.txn_id!r} "
                    f"({_acct_type_abbr(dest_acct.account_type)} {dest_acct.account_no}, "
                    f"{dst_txn.currency} {dst_txn.amount:,.2f}, {inst}), "
                    f"mBK-FX (source amount {src_amount:,.2f} {src_txn.currency})"
                )
                if warn not in statement.warnings:
                    statement.warnings.append(warn)
                break

    # Record detection stats in extras.
    _record_detection_stat(statement, "currency_conversion_detected", matched_pairs)

    return statement


def link_cc_payments(statement: ParsedStatement) -> ParsedStatement:
    """Link credit card payments from current accounts to credit card
    transactions at the same bank.

    When a current account makes a credit card payment (e.g. DBS Current Account
    $500 debit → DBS Credit Card $500 credit), the statement shows a debit on the
    current account side and a corresponding credit on the credit card side, both
    posted on the same date with opposite amounts.

    Linking rules (all must hold):
      1. Same institution
      2. One ``current`` account + one ``credit_card`` account
      3. Same ``posted_date``
      4. Exactly the same absolute amount (no tolerance):
         ``abs(A.amount) == abs(B.amount)``
         (CC payment credits are negative in card accounting, same sign as
         the CA debit — we compare magnitudes, not sums.)
      5. The current-account side's description must look like a payment
         (contain a "payment" / "payment thank you" / "cc payment" token).
         This rejects unrelated same-day, equal-magnitude lines such as an
         INTEREST CREDIT paired with a CCY CONVERSION FEE.
      6. Different account numbers
      7. Neither transaction already flagged ``is_internal_transfer``

    Mutates and returns *statement*. Idempotent (skips already-linked txns).

    Parameters
    ----------
    statement : ParsedStatement
        The consolidated statement (post merge, pre verify_txn_links).

    Returns
    -------
    ParsedStatement
        The same statement, mutated in place with links and warnings added.
    """
    # Build (account_no → institution) lookup from Account.institution.
    institution_by_account: dict[str, str] = {}
    for acct in statement.accounts:
        inst = (acct.institution or "").strip()
        if inst:
            institution_by_account[acct.account_no] = inst

    # Index candidate transactions by posted_date. A CC payment can only pair
    # a current account entry with a credit_card account entry, so each date
    # group must contain at least one of each role.
    by_date: dict[str, list[tuple[int, Account, Transaction, str]]] = {}
    for ai, acct in enumerate(statement.accounts):
        if acct.account_type not in ("current", "credit_card"):
            continue
        for _, txn in enumerate(acct.transactions or []):
            if not txn.posted_date:
                continue
            if txn.is_internal_transfer:
                continue
            by_date.setdefault(txn.posted_date, []).append(
                (ai, acct, txn, acct.account_type)
            )

    matched_pairs = 0
    for posted_date, entries in by_date.items():
        n = len(entries)
        if n < 2:
            continue

        used: set[int] = set()

        for i in range(n):
            if i in used:
                continue
            _, acct_a, txn_a, role_a = entries[i]
            inst_a = institution_by_account.get(acct_a.account_no, "")
            if not inst_a:
                continue

            for j in range(i + 1, n):
                if j in used:
                    continue
                _, acct_b, txn_b, role_b = entries[j]

                # Must be opposite roles: one current, one credit_card.
                if role_a == role_b:
                    continue

                # Must be same institution.
                inst_b = institution_by_account.get(acct_b.account_no, "")
                if not inst_b or inst_a != inst_b:
                    continue

                # Must be different accounts.
                if acct_a.account_no == acct_b.account_no:
                    continue

                # The current-account side must look like a payment. This rejects
                # unrelated same-day, equal-magnitude lines (e.g. an INTEREST
                # CREDIT on the savings account paired with a CCY CONVERSION FEE
                # on the card) from being falsely linked as a CC payment.
                ca_txn = txn_a if role_a == "current" else txn_b
                if not _looks_like_cc_payment(ca_txn.description):
                    continue

                # Must be EXACTLY the same absolute amount (no tolerance). In
                # credit card accounting, a payment to the card is a credit
                # (negative amount reducing the balance owed), same sign as the
                # current account debit — so we compare magnitudes, not sums.
                if Decimal(abs(txn_a.amount)) != Decimal(abs(txn_b.amount)):
                    continue

                # Match found — cross-link.
                used.add(i)
                used.add(j)

                _cross_link(txn_a, txn_b, labels=(REL_CC_PAYMENT,))
                matched_pairs += 1

                # Determine which is current and which is CC for the warning.
                ca_acct = acct_a if role_a == "current" else acct_b
                cc_acct = acct_a if role_a == "credit_card" else acct_b
                warn = (
                    f"CC payment detected: "
                    f"({_acct_type_abbr(ca_acct.account_type)} {ca_acct.account_no}, {inst_a}) → "
                    f"({_acct_type_abbr(cc_acct.account_type)} {cc_acct.account_no}, {inst_a}), "
                    f"amount {abs(txn_a.amount):,.2f}, date {posted_date}"
                )
                if warn not in statement.warnings:
                    statement.warnings.append(warn)
                break  # One match per txn_a; move to next txn_a.

    # Record detection stats in extras.
    _record_detection_stat(statement, "cc_payments_detected", matched_pairs)

    return statement


def _add_investment_writeoff(statement: ParsedStatement, asset_txn: Transaction, ref_inv: set[str]) -> bool:
    """Pair a single-leg investment transfer with a synthetic write-off.

    The asset leg (current/savings) references one of the user's own investment
    account numbers but carries no matching investment-account leg in the IR
    (the investment account often does not record its principal). To keep the
    internal transfer reconciled — so funds-flow analysis nets it to zero —
    synthesise the missing counterparty leg: a *write-off* transaction on the
    referenced investment account with the opposite signed amount, cross-linked
    to the asset leg. Returns True when a write-off was added.
    """
    target = None
    for acct in statement.accounts:
        if (acct.account_type or "").lower() not in _INVESTMENT_ACCOUNT_TYPES:
            continue
        digits = re.sub(r"\D", "", acct.account_no or "")
        if digits and digits in ref_inv:
            target = acct
            break
    if target is None:
        return False
    # Derive the synthetic id the same way normal transactions are identified
    # (deterministic SHA-256 over posted_date/amount/currency/description), using
    # the write-off's own field values — not a suffix on the asset leg's id.
    writeoff_id = generate_txn_id(
        asset_txn.posted_date,
        -asset_txn.amount,
        asset_txn.currency,
        f"Investment transfer write-off (counterparty) — {asset_txn.description}",
    )
    if any((t.txn_id or "") == writeoff_id for t in target.transactions):
        return False
    writeoff = Transaction(
        txn_id=writeoff_id,
        posted_date=asset_txn.posted_date,
        amount=-asset_txn.amount,
        currency=asset_txn.currency,
        description=(
            f"Investment transfer write-off (counterparty) — {asset_txn.description}"
        ),
        is_internal_transfer=True,
        link_labels=[REL_INVESTMENT_TRANSFER],
        linked_txn_ids=[asset_txn.txn_id],
        balance_after=None,
    )
    target.transactions = list(target.transactions) + [writeoff]
    asset_txn.linked_txn_ids = list(asset_txn.linked_txn_ids) + [writeoff_id]
    return True


def link_investment_transfers(statement: ParsedStatement) -> ParsedStatement:
    """Link transfers from an asset account into one of the user's own
    investment accounts (SRS / Unit Trust / Fixed Deposit) and tag them internal.

    Mirrors the other transfer passes but, unlike them, a transfer into an own
    investment account is permitted as a *single* leg. The investment account may
    not record its principal (e.g. only the source bank side is in the
    consolidated IR), so requiring an opposite-sign twin would wrongly leave the
    source debit classified as an expense. This is the one exception to the
    strict two-leg internal-transfer reconciliation; every other internal
    transfer keeps the two-leg rule (see ``pfa-ir-verifier``).

    Two cases are handled:

    * **Both legs present** — an asset-account leg (current/savings/ewallet) and
      an investment-account leg on the same ``posted_date`` with equal magnitude,
      where the asset leg's description references the investment account number.
      Both legs are cross-linked and flagged ``is_internal_transfer`` (label
      ``"investment_transfer"``).
    * **Single leg (source only)** — an asset-account leg whose description
      references one of the user's own investment account numbers but with no
      matching investment leg in the IR. It is flagged ``is_internal_transfer``
      (label ``"investment_transfer"``) and paired with a synthetic write-off
      transaction on the referenced investment account (opposite signed amount,
      cross-linked) so the internal transfer nets to zero in funds-flow
      analysis. The investment side is still excluded from expenses and is not
      flagged as an orphan.

    Mutates and returns *statement*. Idempotent (skips already-linked txns).
    """
    # Match account numbers by their digit-only form so that formatted numbers
    # (e.g. "123-456-789-0") and bare digits in a description ("1234567890")
    # refer to the same account. The asset-leg description carries only the raw digits.
    inv_nos: set[str] = set()
    for acct in statement.accounts:
        if (acct.account_type or "").lower() in _INVESTMENT_ACCOUNT_TYPES:
            digits = re.sub(r"\D", "", acct.account_no or "")
            if digits:
                inv_nos.add(digits)
    if not inv_nos:
        return statement

    # Index candidate legs by posted_date. Investment legs come from investment
    # accounts; asset legs from everything else (current/savings/ewallet/...).
    inv_by_date: dict[str, list[tuple[Transaction, Account]]] = {}
    asset_by_date: dict[str, list[tuple[Transaction, Account]]] = {}
    for acct in statement.accounts:
        at = (acct.account_type or "").lower()
        for txn in (acct.transactions or []):
            if not txn.posted_date or txn.is_internal_transfer:
                continue
            if at in _INVESTMENT_ACCOUNT_TYPES:
                inv_by_date.setdefault(txn.posted_date, []).append((txn, acct))
            else:
                asset_by_date.setdefault(txn.posted_date, []).append((txn, acct))

    matched = 0
    for date, inv_legs in inv_by_date.items():
        asset_legs = asset_by_date.get(date, [])
        if not asset_legs:
            continue
        used_inv: set[int] = set()
        used_asset: set[int] = set()
        for ki, (inv_txn, inv_acct) in enumerate(inv_legs):
            if ki in used_inv:
                continue
            inv_no = re.sub(r"\D", "", inv_acct.account_no or "")
            for ma, (asset_txn, asset_acct) in enumerate(asset_legs):
                if ma in used_asset:
                    continue
                if asset_acct.account_no == inv_acct.account_no:
                    continue
                if abs(abs(inv_txn.amount) - abs(asset_txn.amount)) > 1e-2:
                    continue
                # The asset leg must reference the investment account number — a
                # precise signal that avoids linking unrelated same-day charges.
                if inv_no not in re.findall(r"\d+", asset_txn.description or ""):
                    continue
                used_inv.add(ki)
                used_asset.add(ma)
                _cross_link(inv_txn, asset_txn, labels=(REL_INVESTMENT_TRANSFER,))
                matched += 1
                warn = (
                    f"Investment transfer detected: (asset {asset_acct.account_no}) → "
                    f"(investment {inv_acct.account_no}, {inv_acct.account_type}), "
                    f"amount {abs(asset_txn.amount):,.2f}, date {date}"
                )
                if warn not in statement.warnings:
                    statement.warnings.append(warn)
                break

    # Single-leg: asset legs referencing an own investment account number but
    # with no matched investment leg. Flag them internal without a link.
    matched_single = 0
    for asset_legs in asset_by_date.values():
        for asset_txn, asset_acct in asset_legs:
            if asset_txn.is_internal_transfer:
                continue
            refs = set(re.findall(r"\d+", asset_txn.description or ""))
            ref_inv = refs & inv_nos
            if not ref_inv:
                continue
            asset_txn.is_internal_transfer = True
            if REL_INVESTMENT_TRANSFER not in asset_txn.link_labels:
                asset_txn.link_labels = list(asset_txn.link_labels) + [REL_INVESTMENT_TRANSFER]
            matched_single += 1
            # Pair the single-leg source with a synthetic write-off on the
            # counterparty investment account so the internal transfer nets to
            # zero in funds-flow analysis (see ``_add_investment_writeoff``).
            _add_investment_writeoff(statement, asset_txn, ref_inv)
            # Resolve the formatted investment account number(s) referenced by
            # this asset leg so the warning names the actual account.
            inv_accts = [
                (acct.account_no, acct.account_type, acct.institution)
                for acct in statement.accounts
                if (acct.account_type or "").lower() in _INVESTMENT_ACCOUNT_TYPES
                and re.sub(r"\D", "", acct.account_no or "") in ref_inv
            ]
            if inv_accts:
                inv_target = ", ".join(
                    f"{_acct_type_abbr(t)} {no}, {inst}" for no, t, inst in inv_accts
                )
            else:
                inv_target = ", ".join(sorted(ref_inv))
            warn = (
                f"Investment transfer (single-leg) detected: "
                f"({_acct_type_abbr(asset_acct.account_type)} {asset_acct.account_no}, "
                f"{asset_acct.institution}) → ({inv_target}), "
                f"amount {abs(asset_txn.amount):,.2f}, date {asset_txn.posted_date}"
            )
            if warn not in statement.warnings:
                statement.warnings.append(warn)

    # Record detection stats in extras.
    _record_detection_stat(statement, "investment_detected", matched)
    _record_detection_stat(statement, "investment_synthesized", matched_single)

    return statement
